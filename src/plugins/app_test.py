"""flowerie app test —— 用真实插件进程跑约定用例（§6.5 三条命令之一）。

每个用例的输入 → 预期输出 / 预期错误，结果分五类呈现（前三类是 §6.5 要求的三分类）：

- ``handshake_failure``  握手失败：组件进程 initialize 握手未通过（启动超时 / 协议协商失败 / 入口加载异常）
- ``permission_denied`` 权限拒绝：PluginBus 鉴权拒绝（响应 error.code == "PERMISSION_DENIED"）
- ``wrong_result``      返回值错误：调用成功但返回值与预期不符
- ``pass``              通过
- ``error``             其他基础设施错误（如目标组件未注册 → PLUGIN_NOT_FOUND）

用例形态（cases 列表，每项一个 dict）：

    {"name": "...",                       必填
     "component": "editor_py",            可选：用例归属组件（默认入口组件）
     "event": "message", "payload": {...}, "expect_actions": [...],   event 型
     "call": {"target": "worker_py", "method": "greet", "params": {...}}, "expect": {"result": ...},  call 型
     "expect_error": "PERMISSION_DENIED", 预期错误码（与 expect 互斥；命中也记 pass）
     "approved": ["plugin.call.*"],       覆盖默认授权集合（默认 = 归属组件 manifest 声明权限）
     }

进程与通道：组件进程由 `app_test_harness.AppTestRig` 按 `PluginRuntime` 启动
（initialize 握手 + health 检查复用 runtime.py）；调用走 `PluginBus`（鉴权 / 定向
调用 / trace）；测试端是 `RecordingEndpoint` 的内存队列，不是真 socket、不联网。
"""
import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.plugins import comm
from src.plugins.app_check import EXIT_FATAL, EXIT_ISSUES, EXIT_PASS, ParsedAppSpec, load_app_spec
from src.plugins.app_test_harness import AppTestRig
from src.plugins.manifest import PluginManifest, PluginManifestError

CASES_NAME = "cases.json"

#: 用例结果分类
OUT_PASS = "pass"
OUT_HANDSHAKE_FAILURE = "handshake_failure"
OUT_PERMISSION_DENIED = "permission_denied"
OUT_WRONG_RESULT = "wrong_result"
OUT_ERROR = "error"

#: 响应/预期在报告里的字符上限（超长裁剪，避免报告爆炸）
_BRIEF_LIMIT = 2048


# ===================== 数据类（可序列化） =====================

@dataclass
class CaseResult:
    """单个用例的结果。"""

    name: str
    component: str = ""
    kind: str = ""                        # "call" | "event"
    outcome: str = OUT_ERROR              # 结果分类（§6.5 三分类 + pass + error）
    passed: bool = False                  # 用例是否通过（预期错误码命中也算通过）
    expected: Any = None
    actual: Any = None
    error_code: str = ""
    message: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "component": self.component, "kind": self.kind,
                "outcome": self.outcome, "passed": self.passed,
                "expected": self.expected, "actual": self.actual,
                "error_code": self.error_code, "message": self.message,
                "elapsed_ms": self.elapsed_ms}


@dataclass
class ComponentStatus:
    """组件进程的握手与健康状态。"""

    component: str = ""
    plugin_id: str = ""
    handshake_ok: bool = False
    handshake_error: str = ""
    health: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"component": self.component, "plugin_id": self.plugin_id,
                "handshake_ok": self.handshake_ok,
                "handshake_error": self.handshake_error, "health": dict(self.health)}


@dataclass
class TestReport:
    """test_app 的可序列化报告。exit_code：0=全部通过 1=有用例未通过 2=fatal（清单不可解析）。"""

    app_dir: str = ""
    app_id: str = ""
    cases: List[CaseResult] = field(default_factory=list)
    components: List[ComponentStatus] = field(default_factory=list)
    recorded_actions: List[Dict[str, Any]] = field(default_factory=list)
    evidence: str = "relaxed"
    exit_code: int = EXIT_PASS

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_PASS

    def to_dict(self) -> Dict[str, Any]:
        return {"app_dir": self.app_dir, "app_id": self.app_id, "evidence": self.evidence,
                "exit_code": self.exit_code,
                "cases": [c.to_dict() for c in self.cases],
                "components": [c.to_dict() for c in self.components],
                "recorded_actions": list(self.recorded_actions)}

    def counts(self) -> Dict[str, int]:
        counts = {o: 0 for o in (OUT_PASS, OUT_HANDSHAKE_FAILURE, OUT_PERMISSION_DENIED,
                                 OUT_WRONG_RESULT, OUT_ERROR)}
        for case in self.cases:
            counts[case.outcome] = counts.get(case.outcome, 0) + 1
        return counts


# ===================== 用例加载 =====================

def load_cases(app_dir: str, cases_path: Optional[str] = None) -> Tuple[List[Dict[str, Any]], str]:
    """加载用例：--cases 文件优先，其次应用目录下的 cases.json。"""
    path = cases_path or os.path.join(app_dir, CASES_NAME)
    if not os.path.isfile(path):
        return [], "用例文件不存在: %s" % path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (ValueError, UnicodeDecodeError, OSError) as e:
        return [], "用例文件不可解析: %s" % e
    if not isinstance(raw, list):
        return [], "用例文件必须是数组（每项一个用例对象）"
    return [c for c in raw if isinstance(c, dict)], ""


# ===================== 主入口 =====================

def test_app(app_dir: str, cases: Optional[List[Dict[str, Any]]] = None,
             cases_path: Optional[str] = None) -> TestReport:
    """同步入口：内部跑 asyncio 事件循环。cases 为 None 时从 cases_path / app 目录加载。"""
    return asyncio.run(atest_app(app_dir, cases=cases, cases_path=cases_path))


async def atest_app(app_dir: str, cases: Optional[List[Dict[str, Any]]] = None,
                    cases_path: Optional[str] = None) -> TestReport:
    """异步主体：启动组件进程 → 逐个跑用例 → 生成 TestReport。"""
    report = TestReport(app_dir=os.path.abspath(app_dir))
    spec, fatal, evidence = load_app_spec(app_dir)
    report.evidence = evidence
    if fatal is not None:
        report.exit_code = EXIT_FATAL
        report.cases = [CaseResult(name="(app spec)", outcome=OUT_ERROR,
                                   message=fatal.message, error_code="FATAL")]
        return report
    assert spec is not None
    report.app_id = spec.app_id

    if cases is None:
        cases, err = load_cases(app_dir, cases_path)
        if err and not cases:
            report.exit_code = EXIT_ISSUES
            report.cases = [CaseResult(name="(cases)", outcome=OUT_ERROR, message=err)]
            return report

    rig = AppTestRig(spec.app_id, spec.entry_component, app_dir=os.path.abspath(app_dir))
    manifests = _load_manifests(app_dir, spec)
    try:
        for case in cases:
            report.cases.append(await _run_case(rig, spec, manifests, case))
        for name, proc in sorted(rig.processes.items()):
            report.components.append(ComponentStatus(
                component=name, plugin_id=proc.manifest.id,
                handshake_ok=proc.handshake_ok, handshake_error=proc.handshake_error,
                health=proc.health))
        report.recorded_actions = rig.endpoint.records()
    finally:
        await rig.shutdown_all()

    failed = [c for c in report.cases if not c.passed]
    report.exit_code = EXIT_PASS if not failed else EXIT_ISSUES
    return report


def _load_manifests(app_dir: str, spec: ParsedAppSpec
                    ) -> Dict[str, Tuple[Optional[PluginManifest], str]]:
    """预解析各组件 manifest（无效时给用例一个 error 结果，而不是整个测试失败）。"""
    out: Dict[str, Tuple[Optional[PluginManifest], str]] = {}
    names = set(spec.components.keys()) | {spec.entry_component}
    for name in sorted(names):
        path = os.path.join(app_dir, "components", name, "manifest.json")
        try:
            manifest = PluginManifest.load(path)
        except (PluginManifestError, OSError) as e:
            out[name] = (None, "%s" % e)
            continue
        if manifest.id != name:
            out[name] = (None, "manifest.id=%r 与组件名 %r 不一致" % (manifest.id, name))
            continue
        out[name] = (manifest, "")
    return out


async def _run_case(rig: AppTestRig, spec: ParsedAppSpec,
                    manifests: Dict[str, Tuple[Optional[PluginManifest], str]],
                    case: Dict[str, Any]) -> CaseResult:
    name = str(case.get("name") or "(unnamed)")
    started = time.monotonic()
    rig.reset_approvals()
    component = str(case.get("component") or spec.entry_component)
    call, event = case.get("call"), case.get("event")
    result = CaseResult(name=name, component=component)

    if not call and not event:
        result.outcome = OUT_ERROR
        result.message = "用例必须声明 call 或 event 之一"
        return result
    if event:
        result.kind = "event"
    else:
        result.kind = "call"

    target_component = str((call or {}).get("target") or "") or component
    # call 用例：目标组件（被调方）与归属组件（调用方）都要启动；
    # event 用例：事件钩子可能经绑定/plugin.call 调其它组件，启动全部声明组件以消除顺序依赖。
    if call:
        need = [target_component] + ([component] if component != target_component else [])
    else:
        need = [component] + [c for c in sorted(spec.components.keys()) if c != component]
    for cname in need:
        if cname not in spec.components:
            result.outcome = OUT_ERROR
            result.error_code = "PLUGIN_NOT_FOUND"
            result.message = "组件 %s 未在应用清单中声明" % cname
            result.elapsed_ms = int((time.monotonic() - started) * 1000)
            return result
        manifest, err = manifests.get(cname, (None, "未知组件"))
        if manifest is None:
            if not call and cname != component:
                continue  # 非事件归属组件的清单问题不阻断当前用例
            result.outcome = OUT_ERROR
            result.error_code = "BAD_MANIFEST"
            result.message = "组件 %s manifest 无效: %s" % (cname, err)
            result.elapsed_ms = int((time.monotonic() - started) * 1000)
            return result
        await rig.ensure(cname, manifest,
                         os.path.join(rig.app_dir, "components", cname))

    # 握手失败 → 本用例按 handshake_failure 呈现
    target_proc = rig.processes.get(target_component)
    if target_proc is not None and not target_proc.handshake_ok:
        result.outcome = OUT_HANDSHAKE_FAILURE
        result.component = target_component
        result.message = target_proc.handshake_error
        if target_proc.stderr_tail:
            result.message += " | stderr: " + target_proc.stderr_tail[:400]
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result
    caller_proc = rig.processes.get(component)
    if caller_proc is None:
        result.outcome = OUT_ERROR
        result.message = "调用方组件未启动: %s" % component
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    if case.get("approved") is not None:
        rig.set_approved(component, list(case.get("approved") or []))

    if call:
        await _run_call_case(rig, case, result, caller_proc, target_component)
    else:
        approved = rig.approved_for(component, caller_proc.manifest)
        perms = {str(p).strip().lower() for p in approved if p}
        required = "scheduler" if event == "schedule" else "read_message"
        if required not in perms:
            result.outcome = OUT_PERMISSION_DENIED
            result.error_code = "PERMISSION_DENIED"
            result.message = "未批准权限 %r，事件不投递" % required
            if str(case.get("expect_error") or "") == "PERMISSION_DENIED":
                result.passed = True
                result.message = "符合预期错误码 PERMISSION_DENIED"
            result.elapsed_ms = int((time.monotonic() - started) * 1000)
            return result
        await _run_event_case(case, result, caller_proc)
    result.elapsed_ms = int((time.monotonic() - started) * 1000)
    return result


async def _run_call_case(rig: AppTestRig, case: Dict[str, Any], result: CaseResult,
                         caller_proc: Any, target_component: str) -> None:
    call = case.get("call") or {}
    method = str(call.get("method") or "")
    params = call.get("params") or {}
    request = comm.make_request(target_component, method, params,
                                source=caller_proc.manifest.id, timeout_ms=10000)
    approved = rig.approved_for(result.component, caller_proc.manifest)
    response = await rig.bus.call(caller_proc.manifest.id, request, approved=approved)
    _classify_call(case, response, result)


def _classify_call(case: Dict[str, Any], response: Dict[str, Any], result: CaseResult) -> None:
    """call 用例的判定逻辑（三种结果分类在此裁决）。"""
    expected = case.get("expect")
    expect_error = str(case.get("expect_error") or "")
    if not response.get("ok"):
        error = response.get("error") or {}
        code = str(error.get("code") or "")
        result.error_code = code
        result.message = _brief_text(str(error.get("message") or ""))
        result.actual = _brief({"error": error})
        if code == "PERMISSION_DENIED":
            result.outcome = OUT_PERMISSION_DENIED      # 权限拒绝分类
        else:
            result.outcome = OUT_ERROR                  # 其它结构化错误（PLUGIN_NOT_FOUND 等）
        # 预期错误码命中 → 用例通过（预期就是这类失败）。passed 归 passed、
        # outcome 归 outcome：保留错误**分类**供报告统计（三种结果分类是
        # §6.5 的展示要求），不要把分类覆盖成 pass。
        if expect_error and code == expect_error:
            result.passed = True
            result.message = "符合预期错误码 %s" % code
        return
    actual_result = response.get("result")
    result.actual = _brief({"result": actual_result})
    if expect_error:
        result.outcome = OUT_WRONG_RESULT               # 预期失败却成功 → 返回值错误分类
        result.message = "预期错误码 %s，但调用成功" % expect_error
        return
    expected_result = expected.get("result") if isinstance(expected, dict) else expected
    result.expected = _brief({"result": expected_result}) if expected is not None else None
    if expected is None or actual_result == expected_result:
        result.outcome = OUT_PASS
        result.passed = True
    else:
        result.outcome = OUT_WRONG_RESULT               # 返回值错误分类
        result.message = "返回值与预期不符"


async def _run_event_case(case: Dict[str, Any], result: CaseResult, proc: Any) -> None:
    event = str(case.get("event") or "")
    payload = case.get("payload") or {}
    expected_actions = case.get("expect_actions")
    try:
        actions = await proc.runtime.dispatch_event(event, dict(payload))
    except Exception as e:  # noqa: BLE001 - 插件进程级失败按用例结果呈现
        result.outcome = OUT_ERROR
        result.message = "%s: %s" % (type(e).__name__, e)
        return
    hook_error = str(getattr(proc.runtime, "last_event_error", "") or "")
    result.actual = _brief({"actions": actions, **({"error": hook_error} if hook_error else {})})
    if hook_error:
        result.outcome = OUT_ERROR
        result.error_code = "PLUGIN_ERROR"
        result.message = "插件事件钩子异常: %s" % hook_error
        if str(case.get("expect_error") or "") == "PLUGIN_ERROR":
            result.passed = True
            result.message = "符合预期错误码 PLUGIN_ERROR"
        return
    if expected_actions is None or actions == expected_actions:
        result.outcome = OUT_PASS
        result.passed = True
    else:
        result.outcome = OUT_WRONG_RESULT
        result.message = "事件返回动作与预期不符"
        result.expected = _brief({"actions": expected_actions})


def _brief(value: Any) -> Any:
    """值裁剪（超长文本化，避免报告爆炸）。"""
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return "<unserializable>"
    if len(text) > _BRIEF_LIMIT:
        return text[:_BRIEF_LIMIT] + "…(%d chars)" % len(text)
    return value


def _brief_text(text: str) -> str:
    return text if len(text) <= _BRIEF_LIMIT else text[:_BRIEF_LIMIT] + "…"
