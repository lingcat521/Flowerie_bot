"""第四批审计插件子系统回归测试（tests/test_41_batch4_plugins.py）。

覆盖范围：src/plugins/** 与 plugin_webui_static 的第四批审计修复：
- 插件 WebUI 净化（CSS 转义/拼接/image-set、自闭合标签、URL/link 校验、模板顺序、static 根 symlink）
- manifest ReDoS/args、comm timeout、安装器 max_plugins/URL 异常契约、runtime 大行输出与超时竞态
- Node/Python runner 可重入、能力声明、API 信封、事件/WebUI 钩子异常
- manager on_shutdown/调度清理/memory_tag/emoji/split_reply/ai_client/health/discover
- app 部署/生命周期/测试夹具（布局、绑定主键、幂等 activate、权限模型、顺序独立、打包→部署端到端）
"""
import asyncio
import io
import json
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.plugins import comm
from src.plugins.app_check import check_app
from src.plugins.app_deploy import DeploymentEngine
from src.plugins.app_pack import pack_app
from src.plugins.app_test import (
    OUT_ERROR,
    OUT_PASS,
    OUT_PERMISSION_DENIED,
)
from src.plugins.app_test import (
    test_app as run_test_app,
)
from src.plugins.comm import PluginCommError
from src.plugins.http_action import plugin_http_request
from src.plugins.installer import PluginInstaller, PluginInstallError
from src.plugins.manager import PluginManager
from src.plugins.manifest import PluginManifest, PluginManifestError, regex_is_safe
from src.plugins.router import PluginBus, PluginRouter
from src.plugins.runtime import PluginRuntime, PluginTimeoutError
from src.plugins.webui_loader import PluginWebuiPathError
from src.plugins.webui_security import sanitize_plugin_css, sanitize_plugin_html

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE_RUNNER = os.path.join(ROOT, "src", "plugins", "runner", "node_runner.js")
PY_RUNNER = os.path.join(ROOT, "src", "plugins", "runner", "python_runner.py")


class _Cfg:
    def __init__(self, plugin_dir):
        self.PLUGIN_DIR = str(plugin_dir)
        self.PLUGIN_PROTECTION = "normal"


def _write_plugin_dir(root, plugin_id, code, *, runtime="python", entry="plugin.py",
                      permissions=None, manifest_extra=None):
    d = Path(root) / "plugins" / plugin_id
    d.mkdir(parents=True, exist_ok=True)
    manifest = {"id": plugin_id, "name": plugin_id, "version": "1.0.0",
                "runtime": runtime, "entry": entry, "api_version": "1",
                "permissions": list(permissions or [])}
    if manifest_extra:
        manifest.update(manifest_extra)
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (d / entry).write_text(code, encoding="utf-8")
    return d


# ============================================================ 1. WebUI 安全净化

def test_css_escape_splice_and_image_set_blocked():
    escaped = '@\\69 mport "https://evil.example/x.css"; .a{background:url(\\68 ttps://evil.example/x.png)}'
    css, report = sanitize_plugin_css(escaped)
    assert "@import" not in css and "evil.example" not in css
    assert ".a{background:none}" in css and report

    splice1, rep1 = sanitize_plugin_css('@imjavascript:port "https://evil.example/x.css"; .b{color:blue}')
    assert "@import" not in splice1 and "evil.example" not in splice1 and ".b{color:blue}" in splice1
    assert rep1
    splice2, rep2 = sanitize_plugin_css("a{background:ujavascript:rl(https://evil.example/x.png)}")
    assert "evil.example" not in splice2 and "url(" not in splice2 and rep2

    img, rep3 = sanitize_plugin_css(".a{background-image:image-set('https://evil.example/x.png' 1x)}")
    assert img == "" and rep3
    style_out, style_rep = sanitize_plugin_html(
        '<div style="background-image:image-set(\'https://evil.example/x.png\' 1x)">x</div>')
    assert "image-set" not in style_out and style_rep

    local, local_rep = sanitize_plugin_css(".a{background:url('local.png')}")
    assert "url('local.png')" in local and local_rep == []


def test_html_self_closing_and_url_path_hardening():
    out, rep = sanitize_plugin_html("<div>ok</div><svg/>after")
    assert out == "<div>ok</div>after" and "drop_tag:svg" in rep
    out2, _ = sanitize_plugin_html("<div/><div/>")
    assert out2 == "<div></div><div></div>"
    out3, _ = sanitize_plugin_html("<template/>after")
    assert out3 == "after"
    prefix = "/panel/plugins/webui/demo/static/"
    link, link_rep = sanitize_plugin_html(
        '<link rel="stylesheet" href="/panel/plugins/webui/demo/static/../../panel/logout">',
        style_prefix=prefix)
    assert link == "" and "drop_url:href@link" in link_rep
    ok_link, _ = sanitize_plugin_html(
        '<link rel="stylesheet" href="/panel/plugins/webui/demo/static/style.css">',
        style_prefix=prefix)
    assert 'href="/panel/plugins/webui/demo/static/style.css"' in ok_link
    href_out, href_rep = sanitize_plugin_html(
        '<a href="/\\evil.example/x">x</a><img src="/\\evil.example/p.png" alt="x">')
    assert "evil.example" not in href_out and href_rep
    dotdot, _ = sanitize_plugin_html('<a href="/panel/../logout">x</a>')
    assert ".." not in dotdot


def _write_webui_plugin(root, pid, html, *, manifest_extra=None):
    base = Path(root) / pid
    (base / "webui" / "pages").mkdir(parents=True, exist_ok=True)
    (base / "webui" / "static").mkdir(parents=True, exist_ok=True)
    manifest = {"id": pid, "name": pid, "version": "1.0.0", "runtime": "python",
                "entry": "main.py", "api_version": "1", "permissions": ["web_ui"],
                "web_ui": {"static": "static",
                           "pages": [{"id": "index", "title": "首页", "file": "pages/index.html"}]}}
    if manifest_extra:
        manifest.update(manifest_extra)
    (base / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (base / "webui" / "pages" / "index.html").write_text(html, encoding="utf-8")
    return base


def _manager_for_webui(root, pid, runtime):
    mgr = PluginManager(config=_Cfg(root), repository=SimpleNamespace(list_plugins=lambda: []))
    manifest = PluginManifest.load(str(Path(root) / pid / "manifest.json"))
    row = {"id": pid, "name": manifest.name, "enabled": True,
           "approved_permissions": ["web_ui"], "manifest_json": manifest.to_json(),
           "status": "running"}
    mgr.get_plugin = lambda p: row if p == pid else None
    mgr._manifest_of = lambda r: PluginManifest.from_dict(json.loads(r["manifest_json"]))
    mgr._runtimes[pid] = runtime
    return mgr


def test_template_substitution_is_sanitized_after_render(tmp_path):
    html = (
        '<a href="{{u}}">go</a>'
        '<form method="post" action="/panel/plugins/webui/{{pid}}/{{x}}">'
        '<button>ok</button></form>'
    )
    _write_webui_plugin(tmp_path, "demo", html)

    class _Runtime:
        async def request(self, method, params=None, timeout=None):
            return {"result": {"vars": {"u": "javascript:alert(1)",
                                        "x": "../../../panel/plugins/enable"}}}

    mgr = _manager_for_webui(tmp_path, "demo", _Runtime())
    result, err = asyncio.run(mgr.plugin_webui_render("demo", "index"))
    assert err == "", err
    out = result["html"]
    assert "javascript:" not in out
    assert "../" not in out
    assert "form" not in out or "action=" not in out
    assert "drop_url:href@a" in result["dropped"]
    assert "drop_url:action@form" in result["dropped"]


def test_static_root_symlink_and_large_css_rejected(tmp_path):
    if not hasattr(os, "symlink"):
        pytest.skip("本机不支持 symlink")
    root = tmp_path / "plugins"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET", encoding="utf-8")
    base = _write_webui_plugin(root, "demo", "<p>ok</p>")
    static_dir = base / "webui" / "static"
    static_dir.rmdir()
    try:
        os.symlink(str(outside), str(static_dir))
    except OSError:
        pytest.skip("本机不允许创建 symlink")
    mgr = _manager_for_webui(root, "demo", SimpleNamespace())
    with pytest.raises(PluginWebuiPathError):
        mgr.plugin_webui_static_file("demo", "secret.txt")

    # 静态 CSS 超过 256KB：PluginHtmlError 必须转成 PluginWebuiPathError（HTTP 层统一 404）
    static_dir.unlink()
    static_dir.mkdir()
    (static_dir / "big.css").write_text("a{}" * 90000, encoding="utf-8")
    with pytest.raises(PluginWebuiPathError):
        mgr.plugin_webui_static_file("demo", "big.css")


# ============================================================ 2. Manifest / comm / installer

def test_regex_is_safe_lookaround_atomic_conditional():
    for bad in ["^(?=(a+)+$)", "^(?!((a|aa)+)+$)", "(?>a+)+", "^(?<=(a{1,3}){1,3})$",
                "(?P<x>a)?(?=(b+)+|c)"]:
        assert regex_is_safe(bad) is False, bad
    assert regex_is_safe("^[a-z]+$") is True
    with pytest.raises(PluginManifestError, match="ReDoS"):
        PluginManifest.from_dict({
            "id": "demo", "name": "Demo", "version": "1.0.0", "runtime": "json",
            "entry": "", "api_version": "1", "permissions": ["read_message"],
            "declarations": [{"event": "message",
                              "match": {"text_regex": "^(?=(a+)+$)"},
                              "actions": [{"type": "test"}]}]})


def test_manifest_declaration_args_validation_and_match():
    manifest = PluginManifest.from_dict({
        "id": "cmd_demo", "name": "Cmd", "version": "1.0.0", "runtime": "json",
        "entry": "", "api_version": "1", "permissions": ["read_message"],
        "declarations": [{"event": "message",
                          "match": {"command": "ping", "args": ["x"]},
                          "actions": [{"type": "test"}]}]})
    match = manifest.declarations[0]["match"]
    assert match == {"command": "ping", "args": ["x"]}
    assert PluginManager._rule_matches(match, {"text": "/ping x y"}) is True
    assert PluginManager._rule_matches(match, {"text": "/ping y"}) is False
    with pytest.raises(PluginManifestError, match="args"):
        PluginManifest.from_dict({
            "id": "cmd_bad", "name": "Cmd", "version": "1.0.0", "runtime": "json",
            "entry": "", "api_version": "1", "permissions": ["read_message"],
            "declarations": [{"event": "message",
                              "match": {"command": "ping", "args": [1]},
                              "actions": [{"type": "test"}]}]})


def test_comm_timeout_inf_nan_overflow_structured_errors():
    assert comm.normalize_timeout_ms(float("inf")) == comm.DEFAULT_TIMEOUT_MS
    assert comm.normalize_timeout_ms(float("nan")) == comm.DEFAULT_TIMEOUT_MS
    assert comm.normalize_timeout_ms(True) == comm.DEFAULT_TIMEOUT_MS
    assert comm.normalize_timeout_ms(10 ** 400) == comm.MAX_TIMEOUT_MS
    req = comm.make_request("target", "ping", {}, timeout_ms=float("inf"))
    assert req["timeout"] == comm.DEFAULT_TIMEOUT_MS
    base = comm.make_request("target", "ping", {})
    for bad_timeout in (float("inf"), float("nan"), -1, "10", True):
        req = dict(base)
        req["timeout"] = bad_timeout
        err = comm.validate_request(req)
        assert isinstance(err, PluginCommError)
        assert err.code == "INVALID_ARGUMENT"
    bad_bus_req = dict(base)
    bad_bus_req["timeout"] = float("inf")
    resp = asyncio.run(PluginBus(PluginRouter()).call("caller", bad_bus_req))
    assert resp["ok"] is False and resp["error"]["code"] == "INVALID_ARGUMENT"


def _plugin_zip(plugin_id):
    manifest = json.dumps({
        "id": plugin_id, "name": plugin_id, "version": "1.0.0",
        "runtime": "python", "entry": "plugin.py", "api_version": "1",
        "permissions": []}).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", manifest)
        zf.writestr("plugin.py", "def on_startup(ctx, api=None): return None\n")
    return buf.getvalue()


def test_installer_max_plugins_and_url_exception_contract(tmp_path):
    inst = PluginInstaller(str(tmp_path), max_plugins=1,
                           max_zip_bytes=1024 * 1024, max_unzipped_bytes=1024 * 1024,
                           max_files=20, max_depth=8, max_entry_bytes=512 * 1024)
    inst.install_from_bytes(_plugin_zip("p1"))
    with pytest.raises(PluginInstallError, match="上限"):
        inst.install_from_bytes(_plugin_zip("p2"))
    with pytest.raises(PluginInstallError, match="端口|URL"):
        asyncio.run(inst.install_from_url("https://example.com:99999/a.zip"))
    with pytest.raises(PluginInstallError):
        asyncio.run(inst.install_from_url("https://example.com:abc/a.zip"))


@pytest.mark.asyncio
async def test_installer_and_http_unicode_errors_wrapped(tmp_path, monkeypatch):
    import httpx

    import src.plugins.installer as inst_mod
    from src.plugins import http_action

    class _BoomClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise UnicodeEncodeError("ascii", "例子.测试", 0, 1, "bad host")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(inst_mod, "validate_mcp_server_url", lambda u, allowed=None: (True, ""))
    inst = PluginInstaller(str(tmp_path / "plugins"), max_zip_bytes=1024 * 1024,
                           max_unzipped_bytes=1024 * 1024, max_files=20, max_depth=8,
                           max_entry_bytes=512 * 1024)

    async def _ok_dns(parts):
        return True, "", ["93.184.216.34"]

    monkeypatch.setattr(inst, "_check_dns", _ok_dns)
    monkeypatch.setattr(inst_mod, "build_pinned_request_target",
                        lambda url, ip: (f"https://{ip}/a.zip", {"Host": "xn--fsqu00a.xn--0zwm56d"}, {}))
    monkeypatch.setattr(httpx, "AsyncClient", _BoomClient)
    with pytest.raises(PluginInstallError):
        await inst.install_from_url("https://例子.测试/a.zip")

    # http_action: 非法端口是结构化错误；UnicodeEncodeError 也返回 ok=False 而不是抛异常
    res = await plugin_http_request({"url": "http://example.com:99999/x"})
    assert res["ok"] is False
    monkeypatch.setattr(http_action, "validate_mcp_server_url", lambda u, allowed=None: (True, ""))
    monkeypatch.setattr(http_action, "build_pinned_request_target",
                        lambda url, ip: (f"http://{ip}/x", {"Host": "xn--fsqu00a.xn--0zwm56d"}, {}))
    monkeypatch.setattr(http_action, "_check_dns", lambda parts: _async_list(["93.184.216.34"]))
    res2 = await plugin_http_request({"url": "http://例子.测试/x"})
    assert res2["ok"] is False and "无法编码" in res2["error"]


async def _async_list(value):
    return list(value)


# ============================================================ 3. Node / Python Runner

async def _start_runner(cmd, cwd):
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    return proc


async def _send(proc, obj):
    proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    await proc.stdin.drain()


async def _read_msg(proc, timeout=3.0):
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
    except asyncio.TimeoutError:
        raise AssertionError("runner response timeout") from None
    if not line:
        err = (await proc.stderr.read()).decode("utf-8", errors="replace") if proc.stderr else ""
        raise AssertionError("runner exited: " + err[-500:])
    return json.loads(line.decode("utf-8"))


async def _read_until(proc, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError("等待响应超时")
        msg = await _read_msg(proc, remaining)
        if predicate(msg):
            return msg


async def _wait_id(proc, req_id, timeout=3.0):
    return await _read_until(proc, lambda m: m.get("id") == req_id, timeout)


async def _kill_proc(proc):
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except Exception:  # noqa: BLE001
        pass
    if proc.returncode is None:
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:  # noqa: BLE001
        pass


NODE_PLUGIN = r"""
module.exports = {
  async on_message(event, api) {
    if (event.task === 'nested') {
      const perm = await api.permission_check('send_message');
      const ctx = await api.context_info();
      const callRes = await api.plugin_call('other', 'work', {});
      return { type: 'test', perm, ctx, callRes };
    }
    if (event.task === 'storage') {
      const setRes = await api.storage_set('k1', { a: 1 });
      const got = await api.storage_get('k1');
      const list = await api.storage_list('');
      const del = await api.storage_delete('k1');
      const cfgSet = await api.config_set({ local_key: 7 });
      const cfgGet = await api.config_get();
      return { type: 'test', setRes, got, list, del, cfgSet, cfgGet };
    }
    if (event.task === 'slow') {
      await new Promise((r) => setTimeout(r, 800));
      return { type: 'test', done: true };
    }
    return { type: 'test' };
  },
  async ping(params) { return { pong: true }; },
};
"""


@pytest.mark.asyncio
async def test_node_runner_reentrant_api_envelopes_and_cancel(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用")
    d = tmp_path / "nodeplug"
    d.mkdir()
    (d / "plugin.js").write_text(NODE_PLUGIN, encoding="utf-8")
    proc = await _start_runner(
        [node, NODE_RUNNER, "--dir", str(d), "--entry", "plugin.js", "--plugin-id", "nodeplug"],
        tmp_path)
    try:
        await _send(proc, {"id": 1, "method": "initialize", "params": {"context": {}}})
        init = await _wait_id(proc, 1)
        caps = init["result"]["capabilities"]
        assert "storage.get" in caps and "config.set" in caps and "plugin.call" in caps

        # 1) 钩子等待 engine op 时，入站 plugin.call 必须可重入响应（不排在钩子后）
        await _send(proc, {"id": 2, "method": "event", "params": {
            "event": "message", "payload": {"task": "nested"}}})
        perm_req = await _read_until(proc, lambda m: m.get("method") == "engine")
        assert perm_req["params"]["op"] == "permission.check"
        await _send(proc, {"id": 9001, "method": "plugin.call", "params": {
            "request_id": "r1", "method": "ping", "params": {},
            "trace_id": "t1", "hop_count": 1, "source": {"plugin_id": "b"}}})
        early = await _wait_id(proc, 9001, timeout=1.0)
        assert early["result"]["ok"] is True
        assert early["result"]["result"]["pong"] is True
        await _send(proc, {"id": perm_req["id"], "result": {
            "ok": True, "permission": "send_message", "granted": False}})
        ctx_req = await _read_until(proc, lambda m: m.get("method") == "engine")
        assert ctx_req["params"]["op"] == "context.get"
        await _send(proc, {"id": ctx_req["id"], "result": {
            "ok": True, "result": {"plugin_id": "nodeplug", "runtime": "node"}}})
        call_req = await _read_until(proc, lambda m: m.get("method") == "engine")
        assert call_req["params"]["op"] == "plugin.call"
        await _send(proc, {"id": call_req["id"], "result": {
            "request_id": "r0", "ok": True, "result": {"from": "B"}}})
        ev = await _wait_id(proc, 2)
        action = ev["result"]["actions"][0]
        assert action["perm"] is False
        assert action["ctx"]["plugin_id"] == "nodeplug"
        assert action["callRes"] == {"from": "B"}

        # 2) Node PluginApi 补齐 storage_* / config_set / config_get
        await _send(proc, {"id": 3, "method": "event", "params": {
            "event": "message", "payload": {"task": "storage"}}})
        cfg_req = await _read_until(proc, lambda m: m.get("method") == "engine")
        assert cfg_req["params"]["op"] == "config.get"
        await _send(proc, {"id": cfg_req["id"], "result": {
            "ok": True, "values": {"op_key": 1}}})
        ev3 = await _wait_id(proc, 3)
        a3 = ev3["result"]["actions"][0]
        assert a3["setRes"]["ok"] is True
        assert a3["got"] == {"a": 1}
        assert a3["list"] == ["k1"]
        assert a3["del"] == {"ok": True, "deleted": True}
        assert a3["cfgSet"]["ok"] is True
        assert a3["cfgGet"]["op_key"] == 1 and a3["cfgGet"]["local_key"] == 7

        # 3) 长钩子运行期间 plugin.cancel 可立即处理
        await _send(proc, {"id": 4, "method": "event", "params": {
            "event": "message", "payload": {"task": "slow"}}})
        await asyncio.sleep(0.05)
        await _send(proc, {"id": 9002, "method": "plugin.cancel",
                           "params": {"request_id": "call-1", "reason": "test"}})
        cancel = await _wait_id(proc, 9002, timeout=0.5)
        assert cancel["result"]["ok"] is True and cancel["result"]["cancelled"] is True
        ev4 = await _wait_id(proc, 4, timeout=2.0)
        assert ev4["result"]["actions"][0]["done"] is True
    finally:
        await _kill_proc(proc)


PY_PLUGIN = r"""
def on_startup(context, api=None):
    if api is not None:
        api.plugin.expose("ping", lambda req: {"pong": True})
    return None


def on_message(event, api=None):
    task = event.get("task")
    if task == "nested":
        return {"type": "test", "nested": True}
    if task == "trigger":
        res = api.send_message({"group_id": 1, "message": "hi"})
        return {"type": "test", "sent": bool((res or {}).get("ok"))}
    if task == "ctx":
        info = api.context_info()
        return {"type": "test", "info": info}
    return None


def webui_render(page, context):
    return {"html": "<p>ok</p>"}
"""


@pytest.mark.asyncio
async def test_python_runner_capability_declarations(tmp_path):
    cases = {
        "cap_dict": ('PLUGIN_CAPABILITIES = {"storage": True}\n', "storage"),
        "cap_methods": ('PLUGIN_CAPABILITIES = ["storage.get", "webui.page"]\n', "method"),
        "cap_groups": ('PLUGIN_CAPABILITIES = ("config",)\n', "group"),
    }
    expected = {
        "cap_dict": ["storage.delete", "storage.get", "storage.list", "storage.set"],
        "cap_methods": ["storage.get", "webui.page"],
        "cap_groups": ["config.get", "config.set"],
    }
    for name, (decl, _kind) in cases.items():
        d = tmp_path / name
        d.mkdir()
        (d / "plugin.py").write_text(
            decl + "def on_startup(context, api=None): return None\n", encoding="utf-8")
        proc = await _start_runner(
            [sys.executable, "-I", PY_RUNNER, "--dir", str(d), "--entry", "plugin.py",
             "--plugin-id", name], tmp_path)
        try:
            await _send(proc, {"id": 1, "method": "initialize", "params": {"context": {}}})
            init = await _wait_id(proc, 1)
            assert init["result"]["ok"] is True
            assert sorted(init["result"]["capabilities"]) == expected[name], name
        finally:
            await _kill_proc(proc)


@pytest.mark.asyncio
async def test_python_runner_pumps_nested_event_and_webui_during_wait(tmp_path):
    d = tmp_path / "pyplug"
    d.mkdir()
    (d / "plugin.py").write_text(PY_PLUGIN, encoding="utf-8")
    proc = await _start_runner(
        [sys.executable, "-I", PY_RUNNER, "--dir", str(d), "--entry", "plugin.py",
         "--plugin-id", "pyplug"], tmp_path)
    try:
        await _send(proc, {"id": 1, "method": "initialize", "params": {"context": {}}})
        init = await _wait_id(proc, 1)
        assert init["result"]["ok"] is True

        # 等待 action 响应期间注入普通 event + webui.page，必须原地处理
        await _send(proc, {"id": 2, "method": "event", "params": {
            "event": "message", "payload": {"task": "trigger"}}})
        act = await _read_until(proc, lambda m: m.get("method") == "action")
        assert act["params"]["action"] == "send_message"
        await _send(proc, {"id": 3, "method": "event", "params": {
            "event": "message", "payload": {"task": "nested"}}})
        await _send(proc, {"id": 4, "method": "webui.page", "params": {
            "page": {"id": "index"}, "context": {}}})
        seen_ids = set()
        deadline = time.monotonic() + 1.5
        while not {3, 4} <= seen_ids:
            msg = await _read_msg(proc, max(0.1, deadline - time.monotonic()))
            seen_ids.add(msg.get("id"))
            if msg.get("id") == 3:
                assert msg["result"]["actions"][0]["nested"] is True
            if msg.get("id") == 4:
                assert "<p>ok</p>" in msg["result"]["html"]
        await _send(proc, {"id": act["id"], "result": {"ok": True}})
        ev2 = await _wait_id(proc, 2)
        assert ev2["result"]["actions"][0]["sent"] is True

        # 等待 engine op 响应期间注入 event，也不能丢
        await _send(proc, {"id": 5, "method": "event", "params": {
            "event": "message", "payload": {"task": "ctx"}}})
        eng = await _read_until(proc, lambda m: m.get("method") == "engine")
        assert eng["params"]["op"] == "context.get"
        await _send(proc, {"id": 6, "method": "event", "params": {
            "event": "message", "payload": {"task": "nested"}}})
        ev6 = await _wait_id(proc, 6, timeout=1.0)
        assert ev6["result"]["actions"][0]["nested"] is True
        await _send(proc, {"id": eng["id"], "result": {
            "ok": True, "result": {"plugin_id": "pyplug"}}})
        ev5 = await _wait_id(proc, 5)
        assert ev5["result"]["actions"][0]["info"]["plugin_id"] == "pyplug"
    finally:
        await _kill_proc(proc)


# ============================================================ 4. Runtime

def _runtime_plugin(tmp_path, name, code, *, timeout=3.0):
    d = _write_plugin_dir(tmp_path, name, code, permissions=["read_message"])
    manifest = PluginManifest.load(str(d / "manifest.json"))
    rt = PluginRuntime(manifest.id, manifest, str(d), protection="normal")
    rt._limits["event_timeout"] = timeout
    rt._limits["startup_timeout"] = 5.0
    return rt


@pytest.mark.asyncio
async def test_runtime_accepts_70kb_single_line_and_kills_overflow(tmp_path):
    big = _runtime_plugin(tmp_path, "bigline", """
def on_startup(context, api=None): return None
def on_message(event, api=None):
    return {"type": "send_message", "payload": {"message": "x" * 70000}}
""")
    actions_seen = []

    async def handler(pid, action, payload):
        actions_seen.append((action, len(payload.get("message") or "")))
        return {"ok": True}

    big.set_action_handler(handler)
    await big.start()
    try:
        actions = await big.dispatch_event("message", {"text": "hi"})
        assert actions and len(actions[0]["payload"]["message"]) == 70000
        assert big.status == "running"
    finally:
        await big.shutdown()

    flood = _runtime_plugin(tmp_path, "overflower", """
def on_startup(context, api=None): return None
def on_message(event, api=None):
    return {"type": "send_message", "payload": {"message": "y" * 300000}}
""")
    flood.set_action_handler(lambda pid, action, payload: _ok_async())
    await flood.start()
    try:
        with pytest.raises((ConnectionError, RuntimeError, PluginTimeoutError)):
            await flood.dispatch_event("message", {"text": "hi"})
        assert flood.status == "crashed"
    finally:
        await flood.shutdown()


async def _ok_async():
    return {"ok": True}


@pytest.mark.asyncio
async def test_runtime_timeout_notifies_exit_once_with_timeout_reason(tmp_path):
    for idx in range(2):
        rt = _runtime_plugin(tmp_path, f"slow_{idx}", """
import time
def on_startup(context, api=None): return None
def on_message(event, api=None):
    time.sleep(5)
    return None
""", timeout=5.0)
        exits = []
        rt._on_exit = lambda pid, reason, code, exits=exits: exits.append((pid, reason, code))
        await rt.start()
        rt._limits["event_timeout"] = 0.3
        try:
            with pytest.raises(PluginTimeoutError):
                await rt.dispatch_event("message", {"text": "hi"})
            for _ in range(50):
                if exits:
                    break
                await asyncio.sleep(0.05)
            assert len(exits) == 1, exits
            assert exits[0][0] == f"slow_{idx}" and exits[0][1] == "timeout"
            assert rt.status == "crashed" and rt.proc is None
        finally:
            await rt.shutdown()


# ============================================================ 5. Manager 生命周期 / action

@pytest.mark.asyncio
async def test_manager_disable_runs_on_shutdown_and_cancels_schedules(tmp_path):
    marker = tmp_path / "plugins" / "shutdown_plug" / "shutdown.marker"
    _write_plugin_dir(tmp_path, "shutdown_plug", """
import os
def on_startup(context, api=None): return None
def on_shutdown(context, api=None):
    with open(os.path.join(os.path.dirname(__file__), "shutdown.marker"), "w") as f:
        f.write("ok")
""", permissions=["scheduler"])
    mgr = PluginManager(config=_Cfg(tmp_path),
                        repository=SimpleNamespace(list_plugins=lambda: [],
                                                   get_plugin=lambda pid: None))
    # 用真实注册表行：discover 需要 upsert_plugin / list_plugins
    rows = {}

    class Repo:
        def list_plugins(self):
            return list(rows.values())

        def get_plugin(self, pid):
            return rows.get(pid)

        def upsert_plugin(self, row):
            item = dict(row)
            perms = item.get("approved_permissions")
            if isinstance(perms, (list, tuple)):
                item["approved_permissions"] = ",".join(str(p) for p in perms)
            rows[item["id"]] = item

        def delete_plugin(self, pid):
            rows.pop(pid, None)

    mgr = PluginManager(config=_Cfg(tmp_path / "plugins"), repository=Repo())
    assert mgr.discover() == ["shutdown_plug"]
    ok, msg = await mgr.enable("shutdown_plug", approved_permissions=["scheduler"])
    assert ok, msg
    res = await mgr._handle_action(
        "shutdown_plug", "schedule_register",
        {"name": "t1", "kind": "interval", "when": 30})
    assert res["ok"] is True
    assert mgr._scheduler.list_for("shutdown_plug")
    ok, msg = mgr.disable("shutdown_plug")
    assert ok, msg
    assert mgr._scheduler.list_for("shutdown_plug") == []
    await mgr.shutdown()
    for _ in range(40):
        if marker.is_file():
            break
        await asyncio.sleep(0.05)
    assert marker.is_file(), "disable 必须执行插件 on_shutdown"


class _KvRepo:
    def __init__(self):
        self.kv = {}
        self.rows = {"p": {"id": "p", "enabled": True, "approved_permissions": "storage",
                           "protection": "normal", "manifest_json": "{}"}}

    def get_plugin(self, pid):
        return self.rows.get(pid)

    def list_plugins(self):
        return list(self.rows.values())

    def set_plugin_kv(self, pid, key, value):
        self.kv[(pid, key)] = value

    def get_plugin_kv(self, pid, key):
        return self.kv.get((pid, key))

    def list_plugin_kv(self, pid):
        return [(k, v) for (p, k), v in self.kv.items() if p == pid]

    def delete_plugin_kv(self, pid, key):
        self.kv.pop((pid, key), None)


def test_manager_memory_tag_split_reply_emoji_health_and_ai(tmp_path):
    repo = _KvRepo()
    mgr = PluginManager(config=_Cfg(tmp_path), repository=repo)
    r = asyncio.run(mgr._handle_action("p", "memory_tag", {"name": "fav", "value": "1"}))
    assert r["ok"] is True
    assert repo.kv[("p", "tag:fav")] == "1"

    class Sender:
        def __init__(self):
            self.calls = []

        async def set_react(self, message_id, react_type):
            self.calls.append((message_id, react_type))
            return {"ok": True}

    sender = Sender()
    mgr.sender = sender
    text = "第一句内容比较长需要切分。第二句也在这里！"
    r = asyncio.run(mgr._run_action("p", "split_reply", {"text": text, "limit": 8}))
    assert r["ok"] is True
    assert all(len(seg) <= 8 for seg in r["segments"])
    assert "".join(r["segments"]) == text
    r = asyncio.run(mgr._run_action("p", "emoji", {"message_id": 9, "emoji": 2}))
    assert r["ok"] is True and sender.calls[-1] == (9, 2)
    mgr._runtimes["p"] = SimpleNamespace(proc=SimpleNamespace(pid=4242))
    r = asyncio.run(mgr._run_action("p", "plugin_health", {}))
    assert r["ok"] is True and r["pid"] == 4242

    class Vision:
        async def describe_image(self, url):
            return "a cat"

    class AI:
        vision = Vision()

        async def chat_stream(self, prompt, context):
            yield ["hel", "lo"]

    mgr._ai_client = AI()
    assert asyncio.run(mgr._ext_ai("p", "ai_vision", {"image_url": "http://x/y.png"}))["description"] == "a cat"
    stream = asyncio.run(mgr._ext_ai("p", "ai_stream", {"prompt": "hi"}))
    assert stream["ok"] and stream["text"] == "hello"


def test_manager_install_upload_conflict_does_not_leave_plugin_dir(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()

    class Repo:
        def __init__(self):
            self.rows = {"x": {"id": "x", "enabled": 0, "approved_permissions": "",
                               "protection": "normal", "manifest_json": "{}"}}

        def get_plugin(self, pid):
            return self.rows.get(pid)

        def list_plugins(self):
            return list(self.rows.values())

    mgr = PluginManager(config=_Cfg(plugins), repository=Repo())
    ok, msg = mgr.install_upload(_plugin_zip("x"))
    assert ok is False and "已存在" in msg
    assert not (plugins / "x").exists(), "被拒绝的安装不能把插件目录留在磁盘"


def test_manager_discover_rejects_directory_name_mismatch(tmp_path):
    _write_plugin_dir(tmp_path, "actual_id", "def on_startup(context, api=None): return None\n")
    # 目录名改成 folder_name，但 manifest.id 仍是 actual_id
    src = tmp_path / "plugins" / "actual_id"
    dst = tmp_path / "plugins" / "folder_name"
    src.rename(dst)
    rows = {}

    class Repo:
        def list_plugins(self):
            return list(rows.values())

        def upsert_plugin(self, row):
            rows[row["id"]] = row

        def get_plugin(self, pid):
            return rows.get(pid)

    mgr = PluginManager(config=_Cfg(tmp_path / "plugins"), repository=Repo())
    assert mgr.discover() == []
    assert rows == {}


# ============================================================ 6. App 检查 / 测试 / 打包→部署

def _write_app_component(app_dir, comp, *, manifest_id=None, provides=None, requires=None):
    d = Path(app_dir) / "components" / comp
    d.mkdir(parents=True, exist_ok=True)
    manifest = {"id": manifest_id or comp, "name": comp, "version": "1.0.0",
                "runtime": "python", "entry": "main.py", "api_version": "1",
                "permissions": ["read_message"]}
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (d / "main.py").write_text("def on_startup(context, api=None): return None\n", encoding="utf-8")
    services = {}
    if provides:
        services["provides"] = [{"service": "flowerie.demo.svc", "major": 1,
                                 "methods": [{"name": m} for m in provides]}]
    if requires:
        services["requires"] = [{"service": "flowerie.demo.svc", "major": 1,
                                 "methods": [{"name": m} for m in requires]}]
    if services:
        (d / "services.json").write_text(json.dumps(services), encoding="utf-8")


def _write_multi_binding_app(app_dir, *, p1_methods, p2_methods):
    Path(app_dir).mkdir(parents=True, exist_ok=True)
    spec = {"format": 1, "id": "multi_bind", "version": "1.0.0", "entry_component": "a",
            "components": {"a": "1.0.0", "b": "1.0.0", "p1": "1.0.0", "p2": "1.0.0"},
            "bindings": [
                {"consumer": "a", "alias": "svc", "service": "flowerie.demo.svc",
                 "major": 1, "provider": "p1"},
                {"consumer": "b", "alias": "svc", "service": "flowerie.demo.svc",
                 "major": 1, "provider": "p2"}]}
    (Path(app_dir) / "flowerie.app.json").write_text(json.dumps(spec), encoding="utf-8")
    _write_app_component(app_dir, "a", requires=["foo"])
    _write_app_component(app_dir, "b", requires=["bar"])
    _write_app_component(app_dir, "p1", provides=list(p1_methods))
    _write_app_component(app_dir, "p2", provides=list(p2_methods))


def test_app_check_bindings_are_per_consumer(tmp_path):
    fail_dir = tmp_path / "fail_case"
    _write_multi_binding_app(fail_dir, p1_methods=["foo", "bar"], p2_methods=["foo"])
    report = check_app(str(fail_dir))
    assert report.exit_code == 1
    mismatch = [i for i in report.issues if i.kind == "contract_mismatch"]
    assert mismatch and mismatch[0].component == "b" and mismatch[0].method == "bar"

    pass_dir = tmp_path / "pass_case"
    _write_multi_binding_app(pass_dir, p1_methods=["foo"], p2_methods=["foo", "bar"])
    ok_report = check_app(str(pass_dir))
    assert ok_report.exit_code == 0, ok_report.issues


def test_app_check_rejects_component_manifest_id_mismatch(tmp_path):
    app_dir = tmp_path / "app"
    Path(app_dir).mkdir()
    (Path(app_dir) / "flowerie.app.json").write_text(json.dumps({
        "format": 1, "id": "mismatch_app", "version": "1.0.0", "entry_component": "a",
        "components": {"a": "1.0.0"}, "bindings": []}), encoding="utf-8")
    _write_app_component(app_dir, "a", manifest_id="other_id")
    report = check_app(str(app_dir))
    assert report.exit_code == 1
    assert any(i.kind == "bad_manifest" and i.component == "a" for i in report.issues)


def test_pack_then_deploy_end_to_end(tmp_path):
    src = Path(ROOT) / "tests" / "app_fixtures" / "cli_app"
    out_zip = tmp_path / "cli_demo.zip"
    pack = pack_app(str(src), out_zip=str(out_zip))
    assert pack.ok and pack.exit_code == 0
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with zipfile.ZipFile(out_zip) as zf:
        zf.extractall(extracted)
    engine = DeploymentEngine(str(tmp_path / "data"), min_free_bytes=0)
    try:
        plan = engine.build_plan(str(extracted))
        assert plan.ok, [str(c) for c in plan.conflicts]
        candidate = engine.prepare_switch(plan)
        result = engine.activate(plan, candidate)
        assert result.deployment.status == "active"
        assert engine.load_active("cli_demo").revision == 1
    finally:
        engine.close()


def _cli_app_copy(tmp_path):
    dst = Path(tmp_path) / "cli_app"
    shutil.copytree(Path(ROOT) / "tests" / "app_fixtures" / "cli_app", dst)
    return str(dst)


def test_app_test_single_event_case_is_order_independent(tmp_path):
    app_dir = _cli_app_copy(tmp_path)
    report = run_test_app(app_dir, cases=[{
        "name": "单条事件用例",
        "event": "message",
        "payload": {"text": "/greet flowerie", "group_id": 10001},
        "expect_actions": [{"type": "send_message", "group_id": 10001,
                            "message": "hello flowerie"}],
    }])
    assert report.exit_code == 0, [c.to_dict() for c in report.cases]
    assert report.cases[0].outcome == OUT_PASS and report.cases[0].passed


def test_app_test_permission_gates_events_actions_and_nested_calls(tmp_path):
    app_dir = _cli_app_copy(tmp_path)
    # approved=[] 时事件因缺少 read_message 被拒绝（不再假通过）
    report = run_test_app(app_dir, cases=[{
        "name": "空批准事件",
        "event": "message",
        "payload": {"text": "/greet flowerie", "group_id": 10001},
        "approved": [],
        "expect_actions": [],
    }])
    assert report.cases[0].outcome == OUT_PERMISSION_DENIED
    assert report.cases[0].passed is False
    assert report.recorded_actions == []

    # 事件被允许但内部 api.send_message 动作未批准 -> 记录端不得记录成功动作
    report2 = run_test_app(app_dir, cases=[{
        "name": "动作权限拒绝",
        "component": "worker_py",
        "event": "message",
        "payload": {"text": "/notify", "group_id": 10001},
        "approved": ["read_message"],
        "expect_actions": [],
    }])
    assert report2.cases[0].outcome == OUT_PASS
    assert not any(a["action"] == "send_message" for a in report2.recorded_actions)

    # 嵌套 plugin.call 未批准 -> 钩子异常暴露为该用例失败/错误，而不是静默空动作
    report3 = run_test_app(app_dir, cases=[{
        "name": "嵌套调用权限拒绝",
        "event": "message",
        "payload": {"text": "/greet flowerie", "group_id": 10001},
        "approved": ["read_message"],
        "expect_actions": [{"type": "send_message", "group_id": 10001,
                            "message": "hello flowerie"}],
    }])
    case = report3.cases[0]
    assert case.passed is False
    assert case.outcome == OUT_ERROR
    assert case.error_code == "PLUGIN_ERROR"
    assert not any(a["action"] == "send_message" for a in report3.recorded_actions)
