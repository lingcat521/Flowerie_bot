"""flowerie app check —— 插件应用静态检查（§6.5 三条命令之一）。

输入一个应用目录（含 flowerie.app.json 与 components/<组件>/），输出按
「组件 → 方法/字段 → 问题」定位的检查报告。四类目标问题：

1. missing_dependency    缺失依赖：app.json 声明的组件没有对应目录
2. contract_mismatch     契约不一致：requires 的方法在（绑定 provider 的）provides 里没有同名声明
3. platform_artifact     平台产物缺失：bindings 声明的服务没有 provider（provider 缺失/未提供）
4. undeclared_permission 未声明权限：组件 services.json 声明的权限不在其 manifest.permissions 里

解析逻辑注入：本模块**不直接 import app_spec**（并行 wave 的文件，交付时可能还没入库）。
check_app 接收一个解析器回调；默认回调先尝试 `src.plugins.app_spec.parse_app_spec`
（严格解析器，存在则用），import 失败或不可适配时降级为本模块的宽松结构校验，并在
报告 evidence 字段里注明（"strict" / "relaxed"）。

文件约定（与 §6.3 对齐，本工具定义可检查的最小形态）：

    flowerie.app.json
      { "format": 1, "id": "...", "version": "x.y.z", "entry_component": "...",
        "components": {"<组件>": "x.y.z"},
        "bindings": [{"consumer": "...", "alias": "...", "service": "...",
                      "major": 1, "provider": "..."}] }

    components/<组件>/manifest.json     v1 插件清单（PluginManifest 严格校验，api_version="1"）
    components/<组件>/services.json     可选：{"provides": [...], "requires": [...]}
      provides: [{"service": "...", "major": 1, "methods": ["..."], "permissions": [...]}]
      requires: [{"service": "...", "major": 1, "methods": ["..."], "alias": "...", "permissions": [...]}]

退出码语义：0=pass，1=issues（含 warning），2=fatal-parse-error（flowerie.app.json 不可解析）。
"""
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.plugins.manifest import PluginManifest, PluginManifestError

APP_SPEC_NAME = "flowerie.app.json"
SERVICES_NAME = "services.json"
MAX_APP_SPEC_BYTES = 64 * 1024

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SERVICE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")

#: 退出码
EXIT_PASS = 0
EXIT_ISSUES = 1
EXIT_FATAL = 2

#: 问题类别
KIND_MISSING_DEPENDENCY = "missing_dependency"
KIND_CONTRACT_MISMATCH = "contract_mismatch"
KIND_PLATFORM_ARTIFACT = "platform_artifact"
KIND_UNDECLARED_PERMISSION = "undeclared_permission"
KIND_BAD_MANIFEST = "bad_manifest"
KIND_MISSING_ENTRY = "missing_entry"
KIND_APP_SPEC = "app_spec"
KIND_ORPHAN_COMPONENT = "orphan_component"

#: 严重级别：fatal（不可解析，pack 一律拒绝）/ error（四类问题，pack 拒绝）/ warning（pack 只列出）
SEV_FATAL = "fatal"
SEV_ERROR = "error"
SEV_WARNING = "warning"


# ===================== 数据类（可序列化） =====================

@dataclass
class ParsedAppSpec:
    """应用清单解析结果（解析器回调与宽松/严格解析器共同的返回形态）。"""

    app_id: str = ""
    version: str = ""
    entry_component: str = ""
    components: Dict[str, str] = field(default_factory=dict)   # 组件名 -> 版本
    bindings: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)            # 结构性错误（human-readable）

    def to_dict(self) -> Dict[str, Any]:
        return {"app_id": self.app_id, "version": self.version,
                "entry_component": self.entry_component,
                "components": dict(self.components), "bindings": list(self.bindings),
                "errors": list(self.errors)}


@dataclass
class CheckIssue:
    """一条检查问题：组件 → 方法/字段 → 问题。"""

    kind: str
    severity: str
    component: str
    method: str = ""
    field: str = ""
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "severity": self.severity, "component": self.component,
                "method": self.method, "field": self.field, "message": self.message}


@dataclass
class CheckReport:
    """check_app 的可序列化报告。exit_code：0=pass 1=issues 2=fatal-parse-error。"""

    app_dir: str = ""
    app_id: str = ""
    version: str = ""
    evidence: str = "relaxed"           # strict（app_spec 可用）/ relaxed（本模块宽松校验）
    issues: List[CheckIssue] = field(default_factory=list)
    exit_code: int = EXIT_PASS
    components: List[str] = field(default_factory=list)   # 已检查的组件名

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_PASS

    def to_dict(self) -> Dict[str, Any]:
        return {"app_dir": self.app_dir, "app_id": self.app_id, "version": self.version,
                "evidence": self.evidence, "exit_code": self.exit_code,
                "components": list(self.components),
                "issues": [i.to_dict() for i in self.issues]}


# ===================== 应用清单解析 =====================

def _issue_where(component: str, errors: List[str]) -> Tuple[str, str]:
    """把宽松解析的错误文本拆成 (field, message)；拆不出就整条当 message。"""
    if errors:
        return "flowerie.app.json", "; ".join(errors)
    return component, ""


def relaxed_parse_app_spec(raw: Any) -> ParsedAppSpec:
    """宽松结构校验：只保证形状可消费，不假设 app_spec 的严格规则。"""
    spec = ParsedAppSpec()
    if not isinstance(raw, dict):
        spec.errors.append("flowerie.app.json 必须是 JSON 对象")
        return spec
    if raw.get("format") not in (1, "1"):
        spec.errors.append("format 必须为 1")
    app_id = str(raw.get("id") or "").strip().lower()
    if not _ID_RE.fullmatch(app_id):
        spec.errors.append("id 必须为小写字母开头、≤32 字符的 [a-z0-9_-]")
    version = str(raw.get("version") or "").strip()
    if not _VERSION_RE.fullmatch(version):
        spec.errors.append("version 必须为 x.y.z 格式")
    entry_component = str(raw.get("entry_component") or "").strip()
    if not entry_component:
        spec.errors.append("缺少 entry_component")
    components_raw = raw.get("components")
    if not isinstance(components_raw, dict) or not components_raw:
        spec.errors.append("components 必须是非空对象")
    else:
        for name, ver in components_raw.items():
            name = str(name)
            if not _ID_RE.fullmatch(name):
                spec.errors.append("组件名非法: %r" % name)
                continue
            # 版本可以是字符串，也可以是 {"version": "..."} 对象（宽松兼容）
            if isinstance(ver, dict):
                ver = str(ver.get("version") or "")
            ver = str(ver or "").strip()
            if not _VERSION_RE.fullmatch(ver):
                spec.errors.append("组件 %s 的版本非法: %r" % (name, ver))
            spec.components[name] = ver
    bindings_raw = raw.get("bindings") or []
    if not isinstance(bindings_raw, list):
        spec.errors.append("bindings 必须是数组")
    else:
        for i, b in enumerate(bindings_raw):
            if not isinstance(b, dict):
                spec.errors.append("bindings[%d] 必须是对象" % i)
                continue
            binding = {
                "consumer": str(b.get("consumer") or ""),
                "alias": str(b.get("alias") or ""),
                "service": str(b.get("service") or ""),
                "major": b.get("major"),
                "provider": str(b.get("provider") or ""),
            }
            if not _ID_RE.fullmatch(binding["consumer"]):
                spec.errors.append("bindings[%d].consumer 非法" % i)
            if not _SERVICE_RE.fullmatch(binding["service"]):
                spec.errors.append("bindings[%d].service 非法" % i)
            if not _ID_RE.fullmatch(binding["provider"]):
                spec.errors.append("bindings[%d].provider 非法" % i)
            try:
                binding["major"] = int(b.get("major"))
            except (TypeError, ValueError):
                spec.errors.append("bindings[%d].major 必须是整数" % i)
            spec.bindings.append(binding)
    spec.app_id, spec.version, spec.entry_component = app_id, version, entry_component
    return spec


def default_app_spec_parser(raw: Any) -> ParsedAppSpec:
    """默认解析器回调：优先用并行 wave 的 `app_spec.parse_app_manifest`（严格解析器，
    §6.4「WebUI 与 CLI 的检查功能共用解析器」），不可用则降级本模块的宽松结构校验。

    适配契约：app_spec 入库后提供 ``parse_app_manifest(dict) -> AppManifest``
    （frozen dataclass：format / id / version / entry_component / components /
    bindings），非法输入抛 ``AppSpecError(field, reason)``。本函数把严格结果适配成
    ParsedAppSpec；严格失败时回落宽松结构（让后续组件级检查仍能继续）并把错误
    翻译进 errors。import 失败或 API 不匹配一律降级宽松（不假装严格）。
    """
    try:
        from src.plugins import app_spec  # 延迟 import：并行 wave 文件可能还没入库
    except Exception:  # noqa: BLE001 - 入库前一律降级
        return relaxed_parse_app_spec(raw)
    fn = getattr(app_spec, "parse_app_manifest", None)
    if not callable(fn):
        return relaxed_parse_app_spec(raw)
    try:
        manifest = fn(raw)
    except Exception as e:  # noqa: BLE001 - 严格解析错误翻译成 errors，不降级语义
        spec = relaxed_parse_app_spec(raw)
        field = str(getattr(e, "field", "") or "flowerie.app.json")
        reason = str(getattr(e, "reason", "") or e)
        spec.errors.insert(0, "%s: %s" % (field, reason))
        return spec
    adapted = ParsedAppSpec()
    adapted.app_id = str(getattr(manifest, "id", "") or "")
    adapted.version = str(getattr(manifest, "version", "") or "")
    adapted.entry_component = str(getattr(manifest, "entry_component", "") or "")
    components = getattr(manifest, "components", None)
    if isinstance(components, dict):
        for name, ver in components.items():
            if isinstance(ver, dict):
                ver = ver.get("version")
            adapted.components[str(name)] = str(ver or "")
    for binding in getattr(manifest, "bindings", None) or ():
        if isinstance(binding, dict):
            adapted.bindings.append(binding)
        else:
            adapted.bindings.append({
                "consumer": str(getattr(binding, "consumer", "") or ""),
                "alias": str(getattr(binding, "alias", "") or ""),
                "service": str(getattr(binding, "service", "") or ""),
                "major": getattr(binding, "major", 0),
                "provider": str(getattr(binding, "provider", "") or ""),
            })
    if not (adapted.app_id and adapted.components):
        return relaxed_parse_app_spec(raw)
    return adapted


def load_app_spec(app_dir: str, parser: Optional[Callable[[Any], ParsedAppSpec]] = None,
                  ) -> Tuple[Optional[ParsedAppSpec], Optional[CheckIssue], str]:
    """读取并解析 flowerie.app.json。

    返回 (spec, fatal_issue, evidence)；fatal_issue 非 None 表示不可解析（退出码 2）。
    """
    path = os.path.join(app_dir, APP_SPEC_NAME)
    if not os.path.isfile(path):
        return (None, CheckIssue(KIND_APP_SPEC, SEV_FATAL, "-", field=APP_SPEC_NAME,
                                 message="缺少 %s" % APP_SPEC_NAME), "relaxed")
    if os.path.getsize(path) > MAX_APP_SPEC_BYTES:
        fatal = CheckIssue(KIND_APP_SPEC, SEV_FATAL, "-", field=APP_SPEC_NAME,
                           message="%s 超过 %d 字节上限" % (APP_SPEC_NAME, MAX_APP_SPEC_BYTES))
        return None, fatal, "relaxed"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (ValueError, UnicodeDecodeError, OSError) as e:
        fatal = CheckIssue(KIND_APP_SPEC, SEV_FATAL, "-", field=APP_SPEC_NAME,
                           message="%s 不可解析: %s: %s" % (APP_SPEC_NAME, type(e).__name__, e))
        return None, fatal, "relaxed"
    parse = parser or default_app_spec_parser
    try:
        spec = parse(raw)
    except Exception as e:  # noqa: BLE001 - 注入解析器的异常按 fatal 处理（调用方契约问题）
        fatal = CheckIssue(KIND_APP_SPEC, SEV_FATAL, "-", field=APP_SPEC_NAME,
                           message="应用清单解析器异常: %s: %s" % (type(e).__name__, e))
        return None, fatal, "relaxed"
    evidence = "strict" if _strict_parser_available() else "relaxed"
    return spec, None, evidence


def _strict_parser_available() -> bool:
    try:
        from src.plugins import app_spec  # noqa: F401
        return callable(getattr(app_spec, "parse_app_manifest", None))
    except Exception:  # noqa: BLE001
        return False


# ===================== 组件级解析 =====================

@dataclass
class ComponentInfo:
    """一个组件目录的解析结果。"""

    name: str
    path: str
    manifest: Optional[PluginManifest] = None
    services: Optional[Dict[str, Any]] = None
    errors: List[CheckIssue] = field(default_factory=list)

    @property
    def provides(self) -> List[Dict[str, Any]]:
        return (self.services or {}).get("provides") or []

    @property
    def requires(self) -> List[Dict[str, Any]]:
        return (self.services or {}).get("requires") or []


def _load_json(path: str) -> Tuple[Any, str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh), ""
    except (ValueError, UnicodeDecodeError, OSError) as e:
        return None, "%s 不可解析: %s" % (os.path.basename(path), e)


def _method_names(methods: Any, path: str) -> Tuple[List[str], str]:
    """方法声明兼容两种写法：纯字符串 "greet" 或对象 {"name": "greet", ...}。"""
    if not isinstance(methods, list) or not methods:
        return [], "%s.methods 必须是非空数组" % path
    names: List[str] = []
    for i, m in enumerate(methods):
        if isinstance(m, str):
            name = m
        elif isinstance(m, dict) and isinstance(m.get("name"), str):
            name = m["name"]
        else:
            return [], "%s.methods[%d] 必须是字符串或含 name 的对象" % (path, i)
        if not name:
            return [], "%s.methods[%d] 的方法名为空" % (path, i)
        names.append(name)
    return names, ""


def normalize_services(raw: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """把 services.json 归一成可检查的形态：provides/requires 各为
    {"service", "major", "methods"(名称数组), "permissions"(可缺)} 的列表。"""
    if not isinstance(raw, dict):
        return None, "%s 必须是 JSON 对象" % SERVICES_NAME
    sides: Dict[str, List[Dict[str, Any]]] = {}
    for side in ("provides", "requires"):
        entries = raw.get(side)
        if entries is None:
            sides[side] = []
            continue
        if not isinstance(entries, list):
            return None, "services.%s 必须是数组" % side
        out: List[Dict[str, Any]] = []
        for i, entry in enumerate(entries):
            path = "services.%s[%d]" % (side, i)
            if not isinstance(entry, dict):
                return None, "%s 必须是对象" % path
            if not _SERVICE_RE.fullmatch(str(entry.get("service") or "")):
                return None, "%s.service 非法" % path
            try:
                major = int(entry.get("major"))
            except (TypeError, ValueError):
                return None, "%s.major 必须是整数" % path
            names, err = _method_names(entry.get("methods"), path)
            if err:
                return None, err
            perms = entry.get("permissions", [])
            if not isinstance(perms, list) or not all(isinstance(p_, str) for p_ in perms):
                return None, "%s.permissions 必须是字符串数组" % path
            out.append({"service": str(entry.get("service")), "major": major,
                        "methods": names, "permissions": list(perms)})
        sides[side] = out
    return {"provides": sides["provides"], "requires": sides["requires"], "raw": raw}, ""


def strict_services_error(raw: Any) -> str:
    """严格校验 services.json（复用 app_spec.parse_services_descriptor）；模块未入库
    或不可用时返回 ""（检查继续走本模块的宽松归一）。"""
    try:
        from src.plugins import app_spec
        fn = app_spec.parse_services_descriptor
    except Exception:  # noqa: BLE001
        return ""
    try:
        fn(raw)
    except Exception as e:  # noqa: BLE001
        field = str(getattr(e, "field", "") or SERVICES_NAME)
        reason = str(getattr(e, "reason", "") or e)
        return "严格解析失败 %s: %s" % (field, reason)
    return ""


def _component_entry_issues(info: ComponentInfo) -> List[CheckIssue]:
    """运行时入口文件存在性检查（runtime=python → .py；node → .js/.ts；exec → 可执行位）。"""
    issues: List[CheckIssue] = []
    manifest = info.manifest
    if manifest is None:
        return issues
    runtime = manifest.runtime
    if runtime == "json":
        return issues
    entry = manifest.entry
    if not entry:
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name,
                                 field="manifest.entry", message="manifest 未声明 entry"))
        return issues
    entry_path = os.path.join(info.path, entry)
    if not os.path.isfile(entry_path):
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name, field=entry,
                                 message="运行时入口文件不存在: %s（runtime=%s）" % (entry, runtime)))
        return issues
    if os.path.islink(entry_path):
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name, field=entry,
                                 message="运行时入口文件不能是符号链接: %s" % entry))
        return issues
    if runtime == "python" and not entry.endswith(".py"):
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name, field=entry,
                                 message="runtime=python 的入口必须是 .py 文件: %s" % entry))
    elif runtime == "node" and not entry.endswith((".js", ".ts")):
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name, field=entry,
                                 message="runtime=node 的入口必须是 .js/.ts 文件: %s" % entry))
    elif runtime == "exec" and not os.access(entry_path, os.X_OK):
        issues.append(CheckIssue(KIND_MISSING_ENTRY, SEV_ERROR, info.name, field=entry,
                                 message="runtime=exec 的入口缺少可执行位: %s" % entry))
    return issues


def load_component(app_dir: str, name: str) -> ComponentInfo:
    """加载并校验单个组件目录（manifest + services + 入口文件）。"""
    info = ComponentInfo(name=name, path=os.path.join(app_dir, "components", name))
    manifest_path = os.path.join(info.path, "manifest.json")
    if not os.path.isdir(info.path):
        info.errors.append(CheckIssue(KIND_MISSING_DEPENDENCY, SEV_ERROR, name,
                                      field="components", message="组件目录不存在: components/%s" % name))
        return info
    if not os.path.isfile(manifest_path):
        info.errors.append(CheckIssue(KIND_BAD_MANIFEST, SEV_ERROR, name, field="manifest.json",
                                      message="缺少 manifest.json"))
    else:
        try:
            info.manifest = PluginManifest.load(manifest_path)
            if info.manifest.id != name:
                # 组件目录名 / 应用清单组件键 / manifest.id 必须一致，否则打包路径与运行身份错位
                info.errors.append(CheckIssue(
                    KIND_BAD_MANIFEST, SEV_ERROR, name, field="manifest.id",
                    message="manifest.id=%r 与组件目录名/组件键 %r 不一致"
                            % (info.manifest.id, name)))
            if info.manifest.api_version != "1":
                info.errors.append(CheckIssue(KIND_BAD_MANIFEST, SEV_ERROR, name,
                                              field="manifest.api_version",
                                              message="api_version 仅支持 \"1\"（当前 %r）"
                                                      % info.manifest.api_version))
        except PluginManifestError as e:
            info.errors.append(CheckIssue(KIND_BAD_MANIFEST, SEV_ERROR, name, field="manifest.json",
                                          message="manifest 校验失败: %s" % e))
        except (ValueError, OSError) as e:
            info.errors.append(CheckIssue(KIND_BAD_MANIFEST, SEV_ERROR, name, field="manifest.json",
                                          message="manifest 不可解析: %s" % e))
    services_path = os.path.join(info.path, SERVICES_NAME)
    if os.path.isfile(services_path):
        raw, err = _load_json(services_path)
        if err:
            info.errors.append(CheckIssue(KIND_CONTRACT_MISMATCH, SEV_ERROR, name,
                                          field=SERVICES_NAME, message=err))
        else:
            services, err = normalize_services(raw)
            if err:
                info.errors.append(CheckIssue(KIND_CONTRACT_MISMATCH, SEV_ERROR, name,
                                              field=SERVICES_NAME, message=err))
            else:
                strict_err = strict_services_error(raw)
                if strict_err:
                    info.errors.append(CheckIssue(KIND_CONTRACT_MISMATCH, SEV_ERROR, name,
                                                  field=SERVICES_NAME, message=strict_err))
                else:
                    info.services = services
    info.errors.extend(_component_entry_issues(info))
    return info


# ===================== 主入口 =====================

def check_app(app_dir: str, app_spec_parser: Optional[Callable[[Any], ParsedAppSpec]] = None,
              ) -> CheckReport:
    """检查一个插件应用目录，返回可序列化的 CheckReport。"""
    report = CheckReport(app_dir=os.path.abspath(app_dir))
    spec, fatal, evidence = load_app_spec(app_dir, parser=app_spec_parser)
    report.evidence = evidence
    if fatal is not None:
        report.issues.append(fatal)
        report.exit_code = EXIT_FATAL
        return report
    assert spec is not None

    # 应用清单结构性错误 → error 级 issue（可定位到字段）
    for err in spec.errors:
        where, msg = _issue_where("-", [err])
        report.issues.append(CheckIssue(KIND_APP_SPEC, SEV_ERROR, "-", field=where, message=msg))

    report.app_id, report.version = spec.app_id, spec.version
    report.components = sorted(spec.components.keys())

    components: Dict[str, ComponentInfo] = {}
    for name in sorted(spec.components.keys()):
        info = load_component(app_dir, name)
        components[name] = info
        report.issues.extend(info.errors)

    # entry_component 必须在 components 里（否则连「缺失依赖」都无法定位）
    if spec.entry_component and spec.entry_component not in spec.components:
        report.issues.append(CheckIssue(KIND_APP_SPEC, SEV_ERROR, "-",
                                        field="entry_component",
                                        message="entry_component %r 未在 components 中声明"
                                                % spec.entry_component))

    # ---- 四类问题 ----
    _check_undeclared_permissions(components, report)
    _check_bindings_and_contracts(spec, components, report)
    _check_orphans(app_dir, spec, report)

    fatal_count = sum(1 for i in report.issues if i.severity == SEV_FATAL)
    if fatal_count:
        report.exit_code = EXIT_FATAL
    elif report.issues:
        report.exit_code = EXIT_ISSUES
    else:
        report.exit_code = EXIT_PASS
    return report


def _check_undeclared_permissions(components: Dict[str, ComponentInfo], report: CheckReport) -> None:
    """未声明权限：组件 services.json 声明的权限不在其 manifest.permissions 里。"""
    for name, info in components.items():
        if info.manifest is None or info.services is None:
            continue
        declared = set(info.manifest.permissions)
        for side in ("provides", "requires"):
            for i, entry in enumerate(getattr(info, side)):
                for perm in entry.get("permissions") or []:
                    if perm not in declared:
                        report.issues.append(CheckIssue(
                            KIND_UNDECLARED_PERMISSION, SEV_ERROR, name,
                            field="services.%s[%d].permissions" % (side, i),
                            method=perm,
                            message="权限 %r 未在 manifest.permissions 中声明" % perm))


def _check_bindings_and_contracts(spec: ParsedAppSpec, components: Dict[str, ComponentInfo],
                                  report: CheckReport) -> None:
    """绑定/契约一致性：bindings 服务必须有 provider；requires 的方法必须在 provider 的
    provides 里有同名声明。"""
    # (service, major) -> 提供该契约的组件名集合
    providers: Dict[Tuple[str, int], List[str]] = {}
    for name, info in components.items():
        for entry in info.provides:
            key = (str(entry.get("service") or ""), int(entry.get("major") or 0))
            providers.setdefault(key, []).append(name)

    # 1) 平台产物缺失：bindings 声明的服务无 provider
    for i, binding in enumerate(spec.bindings):
        service = str(binding.get("service") or "")
        major = binding.get("major")
        try:
            major = int(major)
        except (TypeError, ValueError):
            major = 0
        provider = str(binding.get("provider") or "")
        found = providers.get((service, major), [])
        if provider not in found:
            detail = "provider %s 未提供 %s@%s（实际提供者: %s）" % (
                provider or "?", service, major, ", ".join(found) or "无")
            if provider and provider not in components:
                detail = "provider 组件 %s 不存在（%s@%s 无提供者）" % (provider, service, major)
            report.issues.append(CheckIssue(
                KIND_PLATFORM_ARTIFACT, SEV_ERROR, str(binding.get("consumer") or "-"),
                field="bindings[%d]" % i, method=service, message=detail))

    # 2) 契约不一致：requires 的方法不在（绑定 provider 的）provides 同名声明里
    #    绑定按 (consumer, service, major) 精确匹配：不同 consumer 可绑定同一服务到不同 provider
    bindings_by_key: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = {}
    for binding in spec.bindings:
        consumer = str(binding.get("consumer") or "")
        service = str(binding.get("service") or "")
        try:
            major = int(binding.get("major"))
        except (TypeError, ValueError):
            major = 0
        bindings_by_key.setdefault((consumer, service, major), []).append(binding)
    for name, info in components.items():
        if info.services is None:
            continue
        for i, req in enumerate(info.requires):
            service = str(req.get("service") or "")
            try:
                major = int(req.get("major") or 0)
            except (TypeError, ValueError):
                major = 0
            matches = bindings_by_key.get((name, service, major)) or []
            binding = matches[0] if matches else None
            provider_name = str((binding or {}).get("provider") or "")
            provider = components.get(provider_name)
            if provider is None:
                report.issues.append(CheckIssue(
                    KIND_CONTRACT_MISMATCH, SEV_ERROR, name,
                    field="services.requires[%d]" % i, method=service,
                    message="requires 的服务 %s@%s 未建立绑定（无 provider）" % (service, major)))
                continue
            provided_methods = set()
            for p in provider.provides:
                if str(p.get("service") or "") == service and int(p.get("major") or 0) == major:
                    provided_methods.update(m for m in p.get("methods") or [])
            for method in req.get("methods") or []:
                if method not in provided_methods:
                    report.issues.append(CheckIssue(
                        KIND_CONTRACT_MISMATCH, SEV_ERROR, name, method=method,
                        field="services.requires[%d].methods" % i,
                        message="requires 的方法 %r 在 provider %s 的 provides 里没有同名声明"
                                % (method, provider_name)))


def _check_orphans(app_dir: str, spec: ParsedAppSpec, report: CheckReport) -> None:
    """警告级：磁盘上存在但未在 app.json 声明的组件目录。"""
    components_root = os.path.join(app_dir, "components")
    if not os.path.isdir(components_root):
        return
    declared = set(spec.components.keys())
    for name in sorted(os.listdir(components_root)):
        path = os.path.join(components_root, name)
        if not os.path.isdir(path) or name in declared or name.startswith("."):
            continue
        has_manifest = os.path.isfile(os.path.join(path, "manifest.json"))
        if has_manifest:
            report.issues.append(CheckIssue(
                KIND_ORPHAN_COMPONENT, SEV_WARNING, name, field="components",
                message="组件目录存在但未在 %s 中声明" % APP_SPEC_NAME))
