"""跨语言 SDK 契约测试（任务书第 2 份 §十二 / 第 3 份 §十三）。

同一批向量（`tests/fixtures/plugin_protocol_vectors.json`）跑在**真子进程**上：
每种语言的示例插件都是独立进程，用真管道说 Plugin Protocol v1；引擎侧由本测试实现
（含反向 engine op）——**不 mock 协议、不 mock 语言**。

语言可用性：
- 本机缺工具链 / 示例尚未落地 → **skip 并打印原因**（既不是 pass 也不是 fail）；
- CI 装了 go / rustc / javac / node，会真跑，Capability Matrix 只采信这里的结果。
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ROOT, "src/plugins/runner/python_runner.py")
with open(os.path.join(ROOT, "tests/fixtures/plugin_protocol_vectors.json"),
          encoding="utf-8") as _fh:
    VECTORS = json.load(_fh)

#: 语言清单：kind=runner 表示用仓库自带 runner（Python），kind=exec 表示入口即进程
LANGUAGES = {
    "python": {"example": "examples/python-plugin", "kind": "runner", "entry": "plugin.py",
               "needs": []},
    "typescript": {"example": "examples/typescript-plugin", "kind": "exec", "entry": "run.sh",
                   "needs": ["node"]},
    "go": {"example": "examples/go-plugin", "kind": "exec", "entry": "run.sh", "needs": ["go"]},
    "rust": {"example": "examples/rust-plugin", "kind": "exec", "entry": "run.sh",
             "needs": ["rustc"]},
    "java": {"example": "examples/java-plugin", "kind": "exec", "entry": "run.sh",
             "needs": ["javac", "java"]},
}


def _missing_reason(lang: str):
    spec = LANGUAGES[lang]
    example = os.path.join(ROOT, spec["example"])
    if not os.path.isdir(example):
        return "示例未落地：%s（Phase 2 计划内）" % spec["example"]
    entry = os.path.join(example, spec["entry"])
    if not os.path.isfile(entry):
        return "入口缺失：%s" % entry
    missing = [b for b in spec["needs"] if shutil.which(b) is None]
    if missing:
        return "本机缺工具链 %s（CI 有）" % ", ".join(missing)
    return None


class _Peer:
    """测试里的引擎侧：起真示例进程，按向量回答反向 op。"""

    def __init__(self, lang: str, root):
        spec = LANGUAGES[lang]
        self.lang = lang
        self.example = os.path.join(ROOT, spec["example"])
        self.data_dir = os.path.join(str(root), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.proc_dir = self.example
        if spec["kind"] == "runner":
            # Python：runner 用 --dir 定位插件与数据目录 → 复制到 pytest tmp_path 跑，避免污染仓库
            self.proc_dir = os.path.join(str(root), lang)
            shutil.copytree(self.example, self.proc_dir)
            cmd = [sys.executable, "-I", RUNNER, "--dir", self.proc_dir,
                   "--entry", spec["entry"], "--plugin-id", lang + "_demo"]
            self.data_dir = os.path.join(self.proc_dir, "data")
        else:
            cmd = ["/bin/sh", os.path.join(self.example, spec["entry"])]
        self.cmd = cmd
        self.proc = subprocess.Popen(cmd, cwd=self.proc_dir, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, bufsize=1)
        self.seq = 0
        self.engine_ops = []
        self.actions = []               # 插件 -> 引擎的 action（副作用出口）记录
        self.action_handler = None      # 可选：测试注入的 (action, payload) -> result

    # ---- 引擎侧 ----
    def _answer(self, msg):
        op = (msg.get("params") or {}).get("op")
        args = (msg.get("params") or {}).get("args") or {}
        self.engine_ops.append(op)
        if op == "plugin.call":
            # 插件间通信的反向 op：测试充当 Core Router，回**响应模型**（§七）
            result = {"request_id": "vectors-req-from-plugin", "ok": True, "result": {
                "plugin_id": str(args.get("target") or ""), "runtime": "vectors.engine",
                "trace_id": str(args.get("trace_id") or ""),
                "hop_count": int(args.get("hop_count") or 0) + 1,
                "echo": args.get("params") or {}}}
        elif op == "plugin.emit":
            result = {"ok": True, "delivered": 2, "failed": [], "trace_id": args.get("trace_id")}
        elif op == "plugin.cancel":
            result = {"ok": True, "cancelled": True, "request_id": args.get("request_id")}
        elif op == "permission.check":
            want = str(args.get("permission") or "")
            result = {"ok": True, "permission": want, "granted": want == VECTORS["permission"]["granted"]}
        elif op == "config.get":
            result = {"ok": True, "values": dict(VECTORS["engine_values"])}
        elif op == "context.get":
            result = {"ok": True, "result": {"plugin_id": self.lang + "_demo",
                                             "protocol_version": VECTORS["protocol_version"]}}
        else:
            result = {"ok": False, "error": "unknown op"}
        self.proc.stdin.write(json.dumps({"id": msg["id"], "result": result}) + "\n")
        self.proc.stdin.flush()

    def _answer_action(self, msg):
        """插件 -> 引擎的 action：默认拒绝；测试可用 action_handler 接真实 Core（不复制逻辑）。"""
        params = msg.get("params") or {}
        action = str(params.get("action") or "")
        payload = params.get("payload") or {}
        self.actions.append({"action": action, "payload": payload})
        if self.action_handler is None:
            result = {"ok": False, "error": "测试未处理 action: %s" % action}
        else:
            result = self.action_handler(action, payload)
        self.proc.stdin.write(json.dumps({"id": msg["id"], "result": result}) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params=None):
        self.seq += 1
        self.proc.stdin.write(json.dumps({"id": self.seq, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            assert line, "示例进程提前退出（%s）：%s" % (self.lang, self.proc.stderr.read()[-400:])
            msg = json.loads(line)
            if msg.get("method") == "engine":
                self._answer(msg)
                continue
            if msg.get("method") == "action":
                self._answer_action(msg)
                continue
            assert msg.get("id") == self.seq, msg
            return msg

    def initialize(self):
        return self.call("initialize", {"context": {"plugin_dir": self.proc_dir,
                                                    "data_dir": self.data_dir,
                                                    "protocol_version": VECTORS["protocol_version"]}})

    def close(self):
        proc = self.proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001 - 收尾不抛
                        pass


@pytest.fixture
def peer(request, tmp_path):
    lang = request.param
    reason = _missing_reason(lang)
    if reason:
        pytest.skip(reason)
    p = _Peer(lang, tmp_path)
    try:
        yield p
    finally:
        p.close()


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_handshake_declares_protocol_and_capabilities(peer):
    result = peer.initialize()["result"]
    assert result["ok"] is True
    assert result["protocol_version"] == VECTORS["protocol_version"]
    assert result["api_version"] == "1"
    caps = set(result.get("capabilities") or [])
    # **能力对齐**（用户要求 + 任务书 §十四）：五种语言必须声明**完全相同**的能力集合，
    # 不允许某个 SDK 悄悄少一项（这正是 Capability Matrix 不能撒谎的地方）。
    expected = set(VECTORS["required_capabilities"])
    assert caps == expected, "%s 的能力集合与向量不一致：多 %s / 少 %s" % (
        peer.lang, sorted(caps - expected), sorted(expected - caps))


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_event_yields_vector_action(peer):
    peer.initialize()
    actions = peer.call("event", VECTORS["event"])["result"]["actions"]
    assert actions, "%s 没有返回动作" % peer.lang
    assert actions[0] == VECTORS["expected_action"], "%s 的动作与向量不一致：%s" % (peer.lang, actions[0])


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_non_matching_event_yields_no_action(peer):
    peer.initialize()
    actions = peer.call("event", VECTORS["non_matching_event"])["result"]["actions"]
    assert actions == [], "%s 对不匹配事件也返回了动作：%s" % (peer.lang, actions)


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_storage_roundtrip_matches_vector(peer):
    peer.initialize()
    key, value = VECTORS["storage"]["key"], VECTORS["storage"]["value"]
    assert peer.call("storage.set", {"key": key, "value": value})["result"]["ok"] is True
    assert peer.call("storage.get", {"key": key})["result"]["value"] == value
    assert peer.call("storage.list", {})["result"]["keys"] == [key]
    assert peer.call("storage.get", {"key": VECTORS["storage"]["bad_key"]})["result"]["ok"] is False
    assert peer.call("storage.delete", {"key": key})["result"]["deleted"] is True


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_hook_status_reads_storage(peer):
    peer.initialize()
    key, value = VECTORS["storage"]["key"], VECTORS["storage"]["value"]
    peer.call("storage.set", {"key": key, "value": value})
    hook = VECTORS["hook"]
    result = peer.call("hook", {"name": hook["name"], "args": hook["args"]})["result"]
    assert result["ok"] is True
    assert result["result"] == hook["expected_result"], "%s 的 hook 结果不一致：%s" % (peer.lang, result)


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_permission_check_uses_reverse_channel(peer):
    peer.initialize()
    granted = peer.call("permission.check", {"permission": VECTORS["permission"]["granted"]})["result"]
    denied = peer.call("permission.check", {"permission": VECTORS["permission"]["denied"]})["result"]
    assert granted["granted"] is True and denied["granted"] is False
    assert "permission.check" in peer.engine_ops


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_unknown_method_is_protocol_error(peer):
    peer.initialize()
    msg = peer.call("definitely.not.a.method")
    assert "error" in msg and msg["error"], "%s 未对未知方法报协议级错误" % peer.lang


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_shutdown_is_clean(peer):
    peer.initialize()
    assert peer.call("shutdown")["result"]["ok"] is True
    peer.proc.stdin.close()
    assert peer.proc.wait(timeout=10) == 0


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_health_method_is_supported(peer):
    """心跳：五种语言都必须回 {ok: true}（与 Python 的 health_check 对齐）。"""
    peer.initialize()
    result = peer.call("health")["result"]
    assert result.get("ok") is True, "%s 的 health 未返回 ok：%s" % (peer.lang, result)


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_command_event_yields_same_action(peer):
    """命令事件：五种语言的具名钩子（on_command / OnCommand / on_command / onCommand）语义一致。"""
    peer.initialize()
    actions = peer.call("event", VECTORS["command_event"])["result"]["actions"]
    assert actions, "%s 对命令事件没有返回动作" % peer.lang
    assert actions[0] == VECTORS["expected_command_action"], (
        "%s 的命令动作与向量不一致：%s" % (peer.lang, actions[0]))


def test_capability_parity_is_declared_in_every_sdk_source():
    """静态对照：五种 SDK 的源码里都必须出现同一批能力名（防「改了文档没改代码」）。"""
    sources = {
        "python": "src/plugins/runner/python_runner.py",
        "typescript": "sdk/typescript/flowerie_sdk.ts",
        "go": "sdk/go/flowerie/plugin.go",
        "rust": "sdk/rust/src/lib.rs",
        "java": "sdk/java/src/main/java/dev/flowerie/sdk/FloweriePlugin.java",
    }
    for method in VECTORS["required_capabilities"]:
        needle = method.replace(".", "[.]")   # 源码里可能写成字符串或正则，两种都接受
        for lang, rel in sources.items():
            text = Path(ROOT, rel).read_text(encoding="utf-8")
            assert method in text or needle in text, (
                "%s 的 SDK 源码里找不到能力 %s（%s）" % (lang, method, rel))


#: 宿主 API 命名空间 → SDK 里出现的 `ns.member` 都必须在 shim 里有声明
HOST_API_RE = re.compile(r"\b(process|fs|path|readline|Buffer)\.([A-Za-z_$][A-Za-z0-9_$]*)")
TS_SDK = os.path.join(ROOT, "sdk/typescript/flowerie_sdk.ts")
TS_SHIM = os.path.join(ROOT, "sdk/typescript/shims/node.d.ts")
TS_RUNNER = os.path.join(ROOT, "examples/typescript-plugin/run.sh")


def test_typescript_shim_covers_host_apis():
    """零依赖编译：SDK 用到的 Node 宿主 API 必须都在自带的 shim 里声明。

    CI 的 tsc 环境**没有** @types/node（SDK 零 npm 依赖是刻意的设计），
    run.sh 会在缺少 @types/node 时把 shims/node.d.ts 一起传给 tsc
    （实测：不带 shim 时 tsc 报 TS2307 x3 + TS2580，带上后 0 错误）。
    这条静态用例守住「SDK 新增宿主 API 但忘了补声明 → CI 编译挂掉」的回归。
    """
    source = Path(TS_SDK).read_text(encoding="utf-8")
    shim = Path(TS_SHIM).read_text(encoding="utf-8")
    used = sorted({"%s.%s" % (ns, member) for ns, member in HOST_API_RE.findall(source)})
    assert used, "没有解析到宿主 API —— 正则或 SDK 结构变了，请同步更新本用例"
    missing = [name for name in used if name.split(".", 1)[1] not in shim]
    assert not missing, "shims/node.d.ts 缺少这些宿主 API 的声明：%s" % missing
    for module in ("node:fs", "node:path", "node:readline"):
        assert 'declare module "%s"' % module in shim, "shim 缺模块声明：%s" % module
    for glob in ("declare const process", "declare const Buffer"):
        assert glob in shim, "shim 缺全局声明：%s" % glob
    runner = Path(TS_RUNNER).read_text(encoding="utf-8")
    assert "shims/node.d.ts" in runner and "@types/node" in runner, \
        "run.sh 必须在缺少 @types/node 时自动带上 shim（否则 CI 上的 tsc 路径编译不过）"


def test_availability_table_is_reported(capsys):
    """把可用性打印出来（skip 不等于 pass，报告里要能看到谁真的跑了）。"""
    table = []
    for lang in sorted(LANGUAGES):
        reason = _missing_reason(lang)
        table.append("%s=%s" % (lang, "SKIP(%s)" % reason if reason else "RUNNABLE"))
    print("跨语言 SDK 可用性：" + " | ".join(table))
    assert any(_missing_reason(lang) is None for lang in LANGUAGES), \
        "没有任何语言可跑 —— CI 至少要能跑起来（本机允许只有 python/node）"


# ---------------------------------------------------------------- 插件间通信（第 4 份任务书 §五–§二十七）

COMM = VECTORS["comm"]


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_plugin_call_inbound_matches_vector(peer):
    """引擎投递 plugin.call：五种语言都必须按请求模型分派到 expose 的方法并回响应模型。"""
    peer.initialize()
    msg = peer.call("plugin.call", COMM["call_request"])
    result = msg["result"]
    assert result["ok"] is True, "%s 的 plugin.call 未成功：%s" % (peer.lang, result)
    payload = result["result"]
    assert payload["runtime"] != "", payload
    assert payload["trace_id"] == COMM["call_request"]["trace_id"], \
        "%s 没有把 trace_id 原样带进 handler：%s" % (peer.lang, payload)
    assert payload["hop_count"] == COMM["call_request"]["hop_count"], payload
    assert payload["echo"] == COMM["call_request"]["params"], payload


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_plugin_call_unknown_method_is_structured_error(peer):
    peer.initialize()
    request = dict(COMM["call_request"])
    request["method"] = COMM["unknown_method"]
    result = peer.call("plugin.call", request)["result"]
    assert result["ok"] is False, result
    error = result["error"]
    assert error["code"] == "METHOD_NOT_FOUND", "%s 的错误码不一致：%s" % (peer.lang, error)
    assert isinstance(error.get("data"), dict) and error["message"]


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_plugin_event_inbound_is_acked(peer):
    """事件不是 RPC：回的是 {ok, handled}，没有 result（§十 两类消息不混用）。"""
    peer.initialize()
    result = peer.call("plugin.event", COMM["event"])["result"]
    assert result["ok"] is True, result
    assert isinstance(result.get("handled"), int) and result["handled"] >= 0, result
    assert "result" not in result


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_plugin_cancel_is_acknowledged(peer):
    peer.initialize()
    result = peer.call("plugin.cancel", COMM["cancel"])["result"]
    assert result["ok"] is True and result["cancelled"] is True, result


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_hook_comm_call_goes_through_reverse_op(peer):
    """插件侧 plugin.call：经反向 engine op 发出，响应模型 → 本语言的返回/异常语义。"""
    peer.initialize()
    envelope = peer.call("hook", COMM["hook_call"])["result"]
    # hook 的信封是 {ok,result}（协议既有语义，与 status 向量一致）；示例的 comm_call
    # 自己再回一层 {ok,result}/{ok,code}，所以真正要断言的是信封里的那一层。
    assert envelope["ok"] is True, envelope
    hook_return = envelope["result"]
    assert hook_return["ok"] is True, "%s 的 comm_call hook 失败：%s" % (peer.lang, hook_return)
    echoed = hook_return["result"]
    assert echoed["plugin_id"] == COMM["hook_call"]["args"][0], echoed
    assert echoed["echo"] == COMM["hook_call"]["args"][2], echoed
    assert echoed["hop_count"] == 1, "引擎转发时 hop+1（这里由测试侧 Core 实现）"
    assert "plugin.call" in peer.engine_ops, "%s 没有走反向 op 通道" % peer.lang


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_legacy_json_config_edit_keeps_bom_data(peer):
    peer.initialize()
    path = Path(peer.data_dir) / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"old": "旧值"}), encoding="utf-8-sig")
    assert peer.call("config.set", {"values": {"new": 1}})["result"]["ok"]
    assert json.loads(path.read_text(encoding="utf-8-sig")) == {"old": "旧值", "new": 1}


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
@pytest.mark.parametrize("value,encoding", [
    ("旧数据", "utf-8-sig"), ("花🌸", "utf-8"), ("a\fb\bc", "utf-8"),
])
def test_legacy_json_storage(peer, value, encoding):
    peer.initialize()
    path = Path(peer.data_dir) / "storage" / "old.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding=encoding)
    assert peer.call("storage.get", {"key": "old"})["result"]["value"] == value


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_legacy_json_null_overlay_keeps_operator_config(peer):
    peer.initialize()
    path = Path(peer.data_dir) / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("null", encoding="utf-8")
    assert peer.call("config.get")["result"]["values"] == VECTORS["engine_values"]


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_legacy_json_only_requested_keys(peer):
    peer.initialize()
    assert peer.call("config.set", {"values": {"keep": 1, "other": 2}})["result"]["ok"]
    assert peer.call("config.get", {"keys": ["keep", "missing"]})["result"]["values"] == {"keep": 1}


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_legacy_json_refuse_to_overwrite_damaged_config(peer):
    peer.initialize()
    path = Path(peer.data_dir) / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"old": "keep", "partial":'
    path.write_bytes(original)
    assert peer.call("config.get")["result"]["values"] == VECTORS["engine_values"]
    assert not peer.call("config.set", {"values": {"new": 1}})["result"]["ok"]
    assert path.read_bytes() == original


@pytest.mark.parametrize("peer", sorted(LANGUAGES), indirect=True)
def test_legacy_json_damaged_storage_is_not_a_missing_key(peer):
    peer.initialize()
    path = Path(peer.data_dir) / "storage" / "broken.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"unfinished":', encoding="utf-8")
    result = peer.call("storage.get", {"key": "broken"})["result"]
    assert result["ok"] is False and result["error"]
    missing = peer.call("storage.get", {"key": "missing"})["result"]
    assert missing["ok"] is True and missing["value"] is None


def test_typescript_compile_with_global_node_types(tmp_path):
    """Node can resolve NODE_PATH packages that tsc cannot see from the build dir."""
    if not shutil.which("node") or not shutil.which("tsc"):
        pytest.skip("需要 node 和 tsc")
    packages = tmp_path / "global"
    node_types = packages / "@types" / "node"
    node_types.mkdir(parents=True)
    (node_types / "package.json").write_text('{"name":"@types/node"}', encoding="utf-8")
    env = dict(os.environ, NODE_PATH=str(packages), FLOWERIE_FORCE_TSC="1",
               FLOWERIE_TS_BUILD_DIR=str(tmp_path / "build"))
    msg = {"id": 1, "method": "initialize", "params": {"context": {"data_dir": str(tmp_path)}}}
    proc = subprocess.run(["/bin/sh", TS_RUNNER], env=env, cwd=tmp_path,
                          input=json.dumps(msg) + "\n", capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stderr
    assert any(json.loads(line).get("id") == 1 for line in proc.stdout.splitlines())


@pytest.mark.parametrize("source", [
    "examples/multilang-sdk/typescript",
    "tests/app_fixtures/group_journal/components/layout_ts",
])
def test_typescript_component_offline_build(tmp_path, source):
    if not shutil.which("node") or not shutil.which("tsc"):
        pytest.skip("需要 node 和 tsc")
    component = tmp_path / source
    shutil.copytree(Path(ROOT) / source, component, ignore=shutil.ignore_patterns(".build"))
    shutil.copytree(Path(ROOT) / "sdk/typescript", tmp_path / "sdk/typescript")
    env = dict(os.environ, FLOWERIE_FORCE_TSC="1", FLOWERIE_SDK_TS=str(tmp_path / "sdk/typescript"))
    proc = subprocess.run(["/bin/sh", "build.sh"], cwd=component, env=env,
                          capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stderr
    assert (component / ".build/js/index_cjs.js").is_file()
