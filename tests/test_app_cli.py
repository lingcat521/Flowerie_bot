"""tools/app_cli.py 三条命令的验收测试（3.0.0.txt §6.5 开发工具）。

夹具：
- tests/app_fixtures/cli_app/       合法双组件应用（editor_py requires greeter -> worker_py provides）
- tests/app_fixtures/cli_app_bad/   非法变体：四类问题各一 + 一个加载即崩的 broken_py（握手失败）
- tests/app_fixtures/cli_app_fatal/ 不可解析的 flowerie.app.json（fatal-parse-error）

无真网络、无真 socket：测试端是内存记录（RecordingEndpoint）；子进程在用例结束前后
都被 AppTestRig.shutdown_all() 清理。
"""
import hashlib
import json
import os
import stat
import subprocess
import sys
import types
import zipfile

from src.plugins.app_check import EXIT_FATAL, EXIT_ISSUES, EXIT_PASS, ParsedAppSpec, check_app
from src.plugins.app_pack import CHECKSUMS_NAME, pack_app
from src.plugins.app_test import (
    OUT_ERROR,
    OUT_HANDSHAKE_FAILURE,
    OUT_PASS,
    OUT_PERMISSION_DENIED,
    OUT_WRONG_RESULT,
)
from src.plugins.app_test import (
    test_app as run_test_app,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "app_fixtures")
CLI = os.path.join(ROOT, "tools", "app_cli.py")


def fixture(name: str) -> str:
    return os.path.join(FIXTURES, name)


def copy_app(name: str, tmp_path) -> str:
    """把夹具复制到临时目录（真实插件进程会在组件目录下建 data/，不能污染夹具）。"""
    import shutil

    dst = os.path.join(str(tmp_path), name)
    shutil.copytree(fixture(name), dst)
    return dst


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ===================== check =====================

def test_check_pass():
    report = check_app(fixture("cli_app"))
    assert report.exit_code == EXIT_PASS
    assert report.issues == []
    assert report.app_id == "cli_demo"
    assert report.components == ["editor_py", "worker_py"]
    # app_spec 已入库 -> 默认走严格解析器（parse_app_manifest），evidence=strict
    assert report.evidence == "strict"
    assert json.loads(json.dumps(report.to_dict()))["exit_code"] == 0


def test_check_four_problem_kinds():
    report = check_app(fixture("cli_app_bad"))
    assert report.exit_code == EXIT_ISSUES
    kinds = {i.kind for i in report.issues}
    assert kinds == {"missing_dependency", "contract_mismatch", "platform_artifact",
                     "undeclared_permission"}
    # 定位到「组件 -> 方法/字段」
    missing = next(i for i in report.issues if i.kind == "missing_dependency")
    assert missing.component == "helper_py" and missing.field == "components"
    contract = next(i for i in report.issues if i.kind == "contract_mismatch")
    assert contract.component == "editor_py" and contract.method == "render"
    artifact = next(i for i in report.issues if i.kind == "platform_artifact")
    assert artifact.method == "flowerie.demo.layout"
    perm = next(i for i in report.issues if i.kind == "undeclared_permission")
    assert perm.component == "worker_py" and perm.method == "read_group_knowledge"


def test_check_fatal_parse_error():
    report = check_app(fixture("cli_app_fatal"))
    assert report.exit_code == EXIT_FATAL
    assert report.issues and report.issues[0].severity == "fatal"
    assert "不可解析" in report.issues[0].message


def test_check_missing_app_spec(tmp_path):
    report = check_app(str(tmp_path))
    assert report.exit_code == EXIT_FATAL
    assert report.issues[0].kind == "app_spec"


def test_check_relaxed_fallback(tmp_path, monkeypatch):
    """app_spec 不可导入时降级宽松校验，evidence 如实标 relaxed（不假装严格）。"""
    shutil_copy(fixture("cli_app"), tmp_path)
    incompatible = types.ModuleType("src.plugins.app_spec")
    incompatible.parse_app_manifest = None  # API 不匹配 / 不可适配 -> 降级宽松
    import src.plugins as plugins_pkg

    monkeypatch.setitem(sys.modules, "src.plugins.app_spec", incompatible)
    monkeypatch.setattr(plugins_pkg, "app_spec", incompatible)
    report = check_app(str(tmp_path))
    assert report.evidence == "relaxed"
    assert report.exit_code == EXIT_PASS


def test_check_strict_spec_error_surfaces(tmp_path):
    """严格解析器报错时按字段定位成 issue（不吞异常）。"""
    app = tmp_path / "badfmt"
    write(str(app / "flowerie.app.json"), '{"format": 2, "id": "x", "version": "1.0.0",'
                                          ' "entry_component": "a", "components": {"a": "1.0.0"}}')
    report = check_app(str(app))
    assert report.exit_code == EXIT_ISSUES
    issue = next(i for i in report.issues if i.kind == "app_spec")
    assert "format" in issue.message


def test_check_custom_parser_callback(tmp_path):
    """显式注入解析器回调（不依赖 app_spec 是否入库）。"""
    shutil_copy(fixture("cli_app"), tmp_path)

    def parser(raw):
        spec = ParsedAppSpec(app_id="injected", version=raw.get("version", ""),
                             entry_component=raw.get("entry_component", ""),
                             components=raw.get("components", {}),
                             bindings=list(raw.get("bindings") or []))
        return spec

    report = check_app(str(tmp_path), app_spec_parser=parser)
    assert report.app_id == "injected"
    assert report.exit_code == EXIT_PASS


def test_check_entry_file_problems(tmp_path):
    shutil_copy(fixture("cli_app"), tmp_path)
    # node 组件但入口是 .py -> missing_entry（扩展名不符）
    comp = os.path.join(tmp_path, "components", "editor_py")
    data = json.load(open(os.path.join(comp, "manifest.json"), encoding="utf-8"))
    data["runtime"] = "node"
    data["entry"] = "plugin.py"
    json.dump(data, open(os.path.join(comp, "manifest.json"), "w", encoding="utf-8"))
    report = check_app(str(tmp_path))
    assert report.exit_code == EXIT_ISSUES
    assert any(i.kind == "missing_entry" and i.component == "editor_py" for i in report.issues)


def shutil_copy(src: str, dst) -> None:
    import shutil

    shutil.copytree(src, str(dst), dirs_exist_ok=True)


# ===================== test =====================

def test_app_three_outcome_classes(tmp_path):
    report = run_test_app(copy_app("cli_app", tmp_path))
    outcomes = {c.outcome for c in report.cases}
    assert OUT_PERMISSION_DENIED in outcomes
    assert OUT_WRONG_RESULT in outcomes
    assert outcomes <= {OUT_PASS, OUT_WRONG_RESULT, OUT_PERMISSION_DENIED, OUT_ERROR}
    by_name = {c.name: c for c in report.cases}
    # 逐用例断言预期结果（不再只看「存在某个失败用例」）
    greet_ok = by_name["worker greet 通过"]
    assert greet_ok.outcome == OUT_PASS and greet_ok.passed and greet_ok.error_code == ""
    publish = by_name["editor publish 通过"]
    assert publish.outcome == OUT_PASS and publish.passed and publish.error_code == ""
    event_case = by_name["editor 事件经 greeter 链路"]
    assert event_case.outcome == OUT_PASS and event_case.passed and event_case.error_code == ""
    notify = by_name["worker 动作被记录端捕获"]
    assert notify.outcome == OUT_PASS and notify.passed and notify.error_code == ""
    # 「未知方法」用例：结构化错误码 METHOD_NOT_FOUND 命中预期 -> 分类 error 但用例通过
    ghost = by_name["未知方法"]
    assert ghost.outcome == OUT_ERROR and ghost.passed and ghost.error_code == "METHOD_NOT_FOUND"
    # 权限拒绝：预期错误码命中，分类仍是 permission_denied 且用例通过
    denied = by_name["worker greet 权限拒绝"]
    assert denied.outcome == OUT_PERMISSION_DENIED
    assert denied.passed and denied.error_code == "PERMISSION_DENIED"
    # 返回值错误：调用成功但与预期不符
    wrong = by_name["worker greet 返回值错误"]
    assert wrong.outcome == OUT_WRONG_RESULT and not wrong.passed
    assert report.exit_code == EXIT_ISSUES


def test_app_handshake_failure(tmp_path):
    report = run_test_app(copy_app("cli_app_bad", tmp_path))
    assert report.exit_code == EXIT_ISSUES
    broken = next(c for c in report.cases if c.outcome == OUT_HANDSHAKE_FAILURE)
    assert broken.component == "broken_py"
    assert "broken on import" in broken.message
    status = next(s for s in report.components if s.component == "broken_py")
    assert status.handshake_ok is False


def test_app_recorded_endpoint_captures_action(tmp_path):
    """记录端（内存队列）捕获插件 -> 引擎的 send_message 动作；不是真 socket。"""
    report = run_test_app(copy_app("cli_app", tmp_path))
    actions = [a for a in report.recorded_actions
               if a["plugin_id"] == "worker_py" and a["action"] == "send_message"]
    assert actions and actions[-1]["payload"]["group_id"] == 10001
    assert actions[-1]["payload"]["message"] == "notified"


def test_app_fatal_spec():
    report = run_test_app(fixture("cli_app_fatal"))
    assert report.exit_code == EXIT_FATAL


def test_app_components_reports_handshake_and_health(tmp_path):
    report = run_test_app(copy_app("cli_app", tmp_path))
    ok = {s.component: s for s in report.components}
    assert ok["editor_py"].handshake_ok and ok["worker_py"].handshake_ok
    assert ok["worker_py"].health.get("ok") is True


# ===================== pack =====================

def test_pack_valid_zip_checksums(tmp_path):
    out = str(tmp_path / "cli_demo.zip")
    report = pack_app(fixture("cli_app"), out_zip=out)
    assert report.ok and report.exit_code == EXIT_PASS
    assert os.path.isfile(out)
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "flowerie.app.json" in names
        assert CHECKSUMS_NAME in names
        assert "components/editor_py/plugin.py" in names
        assert "components/worker_py/manifest.json" in names
        assert all(not n.startswith("/") and ".." not in n.split("/") for n in names)
        checksums = json.loads(zf.read(CHECKSUMS_NAME))
        assert checksums["format"] == 1 and checksums["app"] == "cli_demo"
        for name in names:
            if name == CHECKSUMS_NAME:
                continue
            digest = hashlib.sha256(zf.read(name)).hexdigest()
            assert checksums["files"][name] == digest, name
    assert set(report.checksums) == {n for n in names if n != CHECKSUMS_NAME}
    assert report.file_count == len(names)


def test_pack_refused_when_check_issues(tmp_path):
    report = pack_app(fixture("cli_app_bad"), out_zip=str(tmp_path / "bad.zip"))
    assert not report.ok
    assert report.exit_code == EXIT_FATAL
    refused_kinds = {i["kind"] for i in report.refused}
    assert refused_kinds == {"missing_dependency", "contract_mismatch", "platform_artifact",
                             "undeclared_permission"}
    assert not os.path.exists(str(tmp_path / "bad.zip"))


def test_pack_platform_layout(tmp_path):
    """node 产物进 platforms/node/；exec 按 manifest 平台/架构声明分目录。"""
    app = tmp_path / "mixed"
    (app / "components" / "layout_node").mkdir(parents=True)
    (app / "components" / "native").mkdir(parents=True)
    write(str(app / "flowerie.app.json"), json.dumps({
        "format": 1, "id": "mixed", "version": "1.0.0", "entry_component": "layout_node",
        "components": {"layout_node": "1.0.0", "native": "1.0.0"}, "bindings": []}))
    write(str(app / "components" / "layout_node" / "manifest.json"), json.dumps({
        "id": "layout_node", "name": "Layout", "version": "1.0.0", "runtime": "node",
        "entry": "run.js", "api_version": "1", "permissions": ["plugin.call"]}))
    write(str(app / "components" / "layout_node" / "run.js"), "console.log('layout');\n")
    write(str(app / "components" / "native" / "manifest.json"), json.dumps({
        "id": "native", "name": "Native", "version": "1.0.0", "runtime": "exec",
        "entry": "bin.sh", "api_version": "1", "permissions": ["plugin.call"],
        "platform": "android", "arch": "arm64"}))
    bin_path = str(app / "components" / "native" / "bin.sh")
    write(bin_path, "#!/bin/sh\necho native\n")
    os.chmod(bin_path, os.stat(bin_path).st_mode | stat.S_IXUSR)
    report = pack_app(str(app), out_zip=str(tmp_path / "mixed.zip"))
    assert report.ok, report.refused
    with zipfile.ZipFile(str(tmp_path / "mixed.zip")) as zf:
        names = set(zf.namelist())
        assert "platforms/node/components/layout_node/run.js" in names
        assert "platforms/android-arm64/components/native/bin.sh" in names
        exec_info = zf.getinfo("platforms/android-arm64/components/native/bin.sh")
        assert exec_info.external_attr >> 16 & 0o111  # 可执行位保留
        assert not any(n.startswith("components/") for n in names)


def test_pack_report_serializable(tmp_path):
    report = pack_app(fixture("cli_app"), out_zip=str(tmp_path / "s.zip"))
    data = json.loads(json.dumps(report.to_dict()))
    assert data["ok"] and data["file_count"] > 0


# ===================== CLI（真实脚本调用） =====================

def _run_cli(*args):
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True,
                          cwd=ROOT, timeout=180)


def test_cli_check_json(tmp_path):
    proc = _run_cli("check", fixture("cli_app"), "--json", "--color", "never")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["exit_code"] == 0 and data["issues"] == []


def test_cli_check_bad_exit_code():
    proc = _run_cli("check", fixture("cli_app_bad"), "--color", "never")
    assert proc.returncode == 1
    assert "missing_dependency" in proc.stdout
    assert "contract_mismatch" in proc.stdout
    assert "platform_artifact" in proc.stdout
    assert "undeclared_permission" in proc.stdout


def test_cli_check_fatal_exit_code():
    proc = _run_cli("check", fixture("cli_app_fatal"), "--color", "never")
    assert proc.returncode == 2


def test_cli_test_json(tmp_path):
    proc = _run_cli("test", copy_app("cli_app", tmp_path), "--json", "--color", "never")
    assert proc.returncode == 1, proc.stderr
    data = json.loads(proc.stdout)
    outcomes = {c["outcome"] for c in data["cases"]}
    assert {"pass", "wrong_result", "permission_denied"} <= outcomes


def test_cli_test_human_output(tmp_path):
    proc = _run_cli("test", copy_app("cli_app_bad", tmp_path), "--color", "never")
    assert proc.returncode == 1
    assert "handshake_failure" in proc.stdout
    assert "✗ 确定" in proc.stdout or "✗" in proc.stdout


def test_cli_pack_json(tmp_path):
    out = str(tmp_path / "via_cli.zip")
    proc = _run_cli("pack", fixture("cli_app"), "--out", out, "--json", "--color", "never")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] and data["zip_path"] == out
    with zipfile.ZipFile(out) as zf:
        assert CHECKSUMS_NAME in zf.namelist()


def test_cli_pack_refused(tmp_path):
    proc = _run_cli("pack", fixture("cli_app_bad"), "--out", str(tmp_path / "x.zip"),
                    "--color", "never")
    assert proc.returncode == 2
    assert "拒绝打包" in proc.stdout


def test_cli_no_subcommand():
    proc = _run_cli()
    assert proc.returncode != 0
