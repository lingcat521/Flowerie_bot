# -*- coding: utf-8 -*-
"""第四批审计 SDK 回归：plugin_sdk / sdk / src.sdk / examples（fix2_sdk 范围）。"""
import asyncio
import json
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PLUGIN_SDK = ROOT / "plugin_sdk"
if str(PLUGIN_SDK) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SDK))

TS_SDK = ROOT / "sdk" / "typescript" / "flowerie_sdk.ts"
TS_EXAMPLE = ROOT / "examples" / "typescript-plugin"
PY_EXAMPLE = ROOT / "examples" / "python-plugin"
PY_RUNNER = ROOT / "src" / "plugins" / "runner" / "python_runner.py"


# ---------------------------------------------------------------- helpers
class _NodePeer:
    """起一个真 node 子进程跑临时 TS 插件，走 JSON-Lines 协议。"""

    def __init__(self, tmp_path, body: str):
        script = tmp_path / "plugin_case.ts"
        sdk = TS_SDK.as_posix()
        script.write_text(f'import {{ FloweriePlugin, normalizeCapabilities }} from "{sdk}";\n{body}', encoding="utf-8")
        self.proc = subprocess.Popen(
            ["node", str(script)], cwd=str(tmp_path), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)

    def call(self, msg_id, method, params=None):
        self.proc.stdin.write(json.dumps({"id": msg_id, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError("node 插件提前退出: " + self.proc.stderr.read())
        return json.loads(line)

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            self.proc.kill()
            self.proc.wait(timeout=5)
        finally:
            for stream in (self.proc.stdout, self.proc.stderr):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass


def _run_example_sh(cwd, env=None, timeout=30):
    msg = {"id": 1, "method": "initialize",
           "params": {"context": {"plugin_id": "typescript_demo"}}}
    return subprocess.run(["/bin/sh", "run.sh"], cwd=str(cwd), env=env,
                          input=json.dumps(msg) + "\n", capture_output=True,
                          text=True, timeout=timeout)


class RecordingApi:
    """记录调用的假 PluginApi（bot._api）。"""

    def __init__(self, responses=None, action_responses=None):
        self.calls = []
        self.responses = dict(responses or {})
        self.action_responses = dict(action_responses or {})

    def _record(self, name, args, kwargs):
        self.calls.append((name, args, kwargs))
        found = self.responses.get(name)
        if callable(found):
            return found(*args, **kwargs)
        if found is not None:
            return found
        return {"ok": True, "message_id": 1, "result": True, "value": 1}

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def fn(*args, **kwargs):
            return self._record(name, args, kwargs)

        return fn

    def call(self, action, payload=None):
        self.calls.append(("call", (action, payload), {}))
        found = self.action_responses.get(action)
        if callable(found):
            return found(action, payload)
        if found is not None:
            return found
        return {"ok": True, "result": True, "message_id": 1}


def _make_bot_with_api(api):
    from flowerie_sdk import FlowerieBot

    bot = FlowerieBot()
    bot.attach(api, module={})
    return bot


# ---------------------------------------------------------------- audit4_sdk #1（TS SDK 部分）
@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_ts_sdk_capabilities_accept_method_names_and_groups(tmp_path):
    body = (
        'const plugin = new FloweriePlugin({ pluginId: "caps", capabilities: ["storage.get", "config.get"] });\n'
        "void plugin.run();\n"
    )
    peer = _NodePeer(tmp_path, body)
    try:
        res = peer.call(1, "initialize", {"context": {"plugin_id": "caps"}})["result"]
        assert res["ok"] is True
        assert res["capabilities"] == ["config.get", "storage.get"]
    finally:
        peer.close()

    # normalizeCapabilities：组名/list/dict 三种声明写法等价，未知项丢弃、去重排序
    script = tmp_path / "norm.ts"
    script.write_text(
        f'import {{ normalizeCapabilities }} from "{TS_SDK.as_posix()}";\n'
        'console.log(JSON.stringify(normalizeCapabilities(["storage", "config.get", "unknown"])));\n'
        'console.log(JSON.stringify(normalizeCapabilities({ storage: true, webui: false })));\n',
        encoding="utf-8")
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0] == ["config.get", "storage.delete", "storage.get", "storage.list", "storage.set"]
    assert lines[1] == ["storage.delete", "storage.get", "storage.list", "storage.set"]


# ---------------------------------------------------------------- audit4_sdk #4
@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_ts_sdk_on_message_and_named_event_hooks(tmp_path):
    body = (
        'const plugin = new FloweriePlugin({ pluginId: "hooks" });\n'
        'plugin.onMessage((ctx, event) => ({ type: "send_message", payload: { group_id: event.group_id, message: "onMessage" } }));\n'
        'plugin.on("message", (ctx, event) => ({ type: "send_message", payload: { group_id: event.group_id, message: "on-message" } }));\n'
        'plugin.on("notice", (ctx, event) => ({ type: "send_message", payload: { group_id: event.group_id, message: "notice-hook" } }));\n'
        "void plugin.run();\n"
    )
    peer = _NodePeer(tmp_path, body)
    try:
        assert peer.call(1, "initialize", {"context": {"plugin_id": "hooks"}})["result"]["ok"] is True
        msg_res = peer.call(2, "event", {"event": "message", "payload": {"group_id": 1, "text": "hi"}})
        messages = [a["payload"]["message"] for a in msg_res["result"]["actions"]]
        assert sorted(messages) == ["on-message", "onMessage"]
        notice_res = peer.call(3, "event", {"event": "notice", "payload": {"group_id": 1}})
        assert [a["payload"]["message"] for a in notice_res["result"]["actions"]] == ["notice-hook"]
    finally:
        peer.close()


# ---------------------------------------------------------------- audit4_sdk #2 / #3
@pytest.mark.asyncio
async def test_plugin_sdk_rule_combinators_and_registration_path():
    from flowerie_sdk import FlowerieBot
    from flowerie_sdk.matcher import (
        collect,
        command,
        rule,
        rule_all,
        rule_not,
        rule_or,
    )

    from src.plugins.manager import PluginManager, _rule_from
    from src.sdk.event import BotEvent

    @command("go", rule=rule_or(rule(text_contains="a"), rule(text_contains="b")))
    async def combo(event):
        return None

    m = collect(combo)[0]
    assert m["rule"] == {"any_of": [{"text_contains": "a"}, {"text_contains": "b"}]}
    ev_bb = BotEvent({"kind": "message", "scope": "group", "text": "bb", "user_id": 1, "group_id": 2})
    ev_cc = BotEvent({"kind": "message", "scope": "group", "text": "cc", "user_id": 1, "group_id": 2})
    assert await _rule_from(m["rule"]).amatches(ev_bb) is True
    assert await _rule_from(m["rule"]).amatches(ev_cc) is False

    # 组合器 + 旧 {"conditions": ...} 包装 + not/all_of
    assert await _rule_from({"any_of": [{"conditions": {"text_contains": "a"}},
                                        {"conditions": {"text_contains": "b"}}]}).amatches(ev_bb) is True
    assert await _rule_from(rule_all(rule(text_contains="b"), rule(is_group=True))).amatches(ev_bb) is True
    assert await _rule_from(rule_not(rule(text_contains="x"))).amatches(ev_bb) is True
    assert await _rule_from(rule_not(rule(text_contains="b"))).amatches(ev_bb) is False
    assert rule(is_group=True) + rule(user_id=1) == {"is_group": True, "user_id": 1}

    # 走真实 matcher_register 编译路径（_act_matcher_register -> _rule_from -> Matcher）
    bot = FlowerieBot()
    api = RecordingApi(responses={"matcher_register": {"ok": True}})
    mod = {"__name__": "demo_rules", "combo": combo}
    bot.attach(api, module=mod)
    assert bot.register()["ok"] is True
    payload = next(call for call in api.calls if call[0] == "matcher_register")[1][0]
    pm = object.__new__(PluginManager)
    pm._matchers = {}
    res = pm._act_matcher_register("demo_rules", {"matchers": payload})
    assert res["ok"] is True and res["count"] == 1 and res["errors"] == []
    compiled = pm._matchers["demo_rules"][0]
    ev_cmd = BotEvent({"kind": "message", "scope": "group", "text": "go bb",
                       "user_id": 1, "group_id": 2})
    ev_cmd_cc = BotEvent({"kind": "message", "scope": "group", "text": "go cc",
                          "user_id": 1, "group_id": 2})
    assert await compiled.amatches(ev_cmd) is True
    assert await compiled.amatches(ev_cmd_cc) is False


def test_plugin_sdk_require_permission_both_forms():
    from flowerie_sdk.matcher import collect, command, keyword, require_permission

    @command("ban")
    @require_permission("group_admin")
    async def stacked_below(event):
        return None

    @require_permission("group_owner")
    @command("ban2")
    async def stacked_above(event):
        return None

    @command("ban3", rule=require_permission("bot_admin"))
    async def rule_form(event):
        return None

    assert collect(stacked_below)[0]["rule"] == {"is_group_admin": True}
    assert collect(stacked_above)[0]["rule"] == {"is_group_owner": True}
    assert collect(rule_form)[0]["rule"] == {"is_bot_admin": True}

    @command("multi")
    @keyword("multi")
    @require_permission("group_admin")
    async def multi(event):
        return None

    assert [m["rule"] for m in collect(multi)] == [{"is_group_admin": True}, {"is_group_admin": True}]

    def _bad():
        @command("bad", rule=lambda ev, bot: True)
        async def bad(event):
            return None

    with pytest.raises(TypeError):
        _bad()
    with pytest.raises(ValueError):
        require_permission("no_such_kind")


@pytest.mark.asyncio
async def test_plugin_sdk_custom_predicate_local_filter_and_block():
    from flowerie_sdk import FlowerieBot
    from flowerie_sdk.matcher import keyword, rule

    api = RecordingApi(responses={"matcher_register": {"ok": True}})
    bot = FlowerieBot()
    calls = []

    @keyword("hi", priority=10, name="first", block=True,
             rule=rule(custom=lambda ev, bot_: ev.text.endswith("!x")))
    async def first(ev):
        calls.append("first")

    async def _async_pred(ev, bot_):
        return ev.user_id == 42

    @keyword("hi", priority=0, name="second", rule=rule(custom=_async_pred))
    async def second(ev):
        calls.append("second")

    mod = {"__name__": "demo_pred", "first": first, "second": second}
    bot.attach(api, module=mod)
    assert bot.register()["ok"] is True
    matchers = next(call for call in api.calls if call[0] == "matcher_register")[1][0]
    json.dumps(matchers)  # 上报内容必须可 JSON 序列化（callable 已剥离）
    by_name = {m["name"]: m for m in matchers}
    assert by_name["first"]["block"] is False  # 交给 SDK 本地匹配成功后再阻断
    assert by_name["second"]["block"] is False

    ev_no = {"kind": "message", "scope": "group", "group_id": 1, "user_id": 42, "text": "hi",
             "matched": [{"name": "first", "kind": "keyword", "args": "", "block": False},
                         {"name": "second", "kind": "keyword", "args": "", "block": False}]}
    await bot.route(ev_no)
    assert calls == ["second"]  # first 本地谓词不满足：不执行，也不阻断 second

    calls.clear()
    ev_yes = {"kind": "message", "scope": "group", "group_id": 1, "user_id": 42, "text": "hi!x",
              "matched": [{"name": "first", "kind": "keyword", "args": "", "block": False},
                          {"name": "second", "kind": "keyword", "args": "", "block": False}]}
    await bot.route(ev_yes)
    assert calls == ["first"]  # block=True 命中后阻断后续 matcher


# ---------------------------------------------------------------- audit4_adapters #11
@pytest.mark.asyncio
async def test_plugin_sdk_route_invokes_all_matched_handlers_and_block():
    from flowerie_sdk.matcher import keyword

    bot = _make_bot_with_api(RecordingApi())
    calls = []

    @keyword("hi", priority=10, name="first")
    async def first(ev):
        calls.append(("first", ev.matcher_name))

    @keyword("hi", priority=0, name="second")
    async def second(ev):
        calls.append(("second", ev.matcher_name))

    @keyword("hi", priority=5, name="stopper", block=True)
    async def stopper(ev):
        calls.append(("stopper", ev.matcher_name))

    @keyword("hi", priority=0, name="last")
    async def last(ev):
        calls.append(("last", ev.matcher_name))

    bot._handlers = [(m, fn) for fn in (first, second, stopper, last)
                     for m in fn.__flowerie_matchers__]
    await bot.route({"kind": "message", "scope": "group", "group_id": 1, "user_id": 2,
                     "text": "hi", "matched": [
                         {"name": "first", "kind": "keyword", "args": "", "block": False},
                         {"name": "second", "kind": "keyword", "args": "", "block": False}]})
    assert calls == [("first", "first"), ("second", "second")]

    calls.clear()
    await bot.route({"kind": "message", "scope": "group", "group_id": 1, "user_id": 2,
                     "text": "hi", "matched": [
                         {"name": "stopper", "kind": "keyword", "args": "", "block": True},
                         {"name": "last", "kind": "keyword", "args": "", "block": False}]})
    assert calls == [("stopper", "stopper")]


# ---------------------------------------------------------------- audit4_sdk #5 #6 #7 #9 + adapters #7
@pytest.mark.asyncio
async def test_plugin_sdk_requests_userinfo_kick_and_contexts():
    from flowerie_sdk.gap_sdk import FriendRequest, GroupRequest

    api = RecordingApi(responses={
        "handle_friend_request": {"ok": True, "done": "friend"},
        "handle_group_request": {"ok": True, "done": "group"},
        "get_user": {"ok": True, "user_id": 10001, "nickname": "x"},
        "group_kick": {"ok": True},
        "group_ban": {"ok": True},
    })
    bot = _make_bot_with_api(api)

    assert FriendRequest(bot, flag="F1").approve("备注")["done"] == "friend"
    assert api.calls[-1][:2] == ("handle_friend_request", ("F1", True, "备注"))
    assert FriendRequest(bot, flag="F1").deny()["done"] == "friend"
    assert api.calls[-1][1] == ("F1", False, "")
    assert GroupRequest(bot, flag="G1").approve("理由")["done"] == "group"
    assert api.calls[-1][1] == ("G1", True, "理由")
    assert GroupRequest(bot, flag="G1").deny()["done"] == "group"
    assert api.calls[-1][1] == ("G1", False, "")

    info = await bot.user(10001).info()
    assert info["nickname"] == "x"
    assert api.calls[-1][0] == "get_user" and api.calls[-1][1][0] == {"user_id": 10001}

    assert await bot.group(123).kick(456, reject_add=True) is True
    assert api.calls[-1][0] == "group_kick"
    assert api.calls[-1][1][0] == {"group_id": 123, "user_id": 456, "reject_add": True}
    assert await bot.group(123).kick(456) is True
    assert api.calls[-1][1][0]["reject_add"] is False

    assert await bot.group(123).mute(456, 60) is True
    assert api.calls[-1][0] == "group_ban"
    assert api.calls[-1][1][0] == {"group_id": 123, "user_id": 456, "duration": 60}

    # adapters #7：file_url 对 data=None / 字符串 / dict 都稳定
    class FileApi:
        def __init__(self, result):
            self.result = result

        def call(self, action, payload):
            return self.result

    from flowerie_sdk.contexts import GroupContext

    assert await GroupContext(SimpleNamespace(_api=FileApi({"ok": True, "data": None})), 1).file_url("f") is None
    assert await GroupContext(SimpleNamespace(_api=FileApi({"ok": True, "data": "bad"})), 1).file_url("f") is None
    assert await GroupContext(SimpleNamespace(_api=FileApi({"ok": True, "data": {"url": "https://x/f"}})), 1).file_url("f") == "https://x/f"
    assert await GroupContext(SimpleNamespace(_api=FileApi({"ok": True, "url": "https://x/direct"})), 1).file_url("f") == "https://x/direct"


@pytest.mark.asyncio
async def test_plugin_sdk_reply_private_keeps_reply_id():
    from flowerie_sdk.event import BotEvent

    api = RecordingApi(responses={
        "send_reply": {"ok": True, "message_id": 1},
        "send_private_message": {"ok": True, "message_id": 2},
    })
    bot = _make_bot_with_api(api)
    ev_g = BotEvent({"kind": "message", "scope": "group", "group_id": 100, "user_id": 1,
                     "message_id": 777, "text": "hi"}, bot)
    ev_p = BotEvent({"kind": "message", "scope": "private", "user_id": 1,
                     "message_id": 888, "text": "hi"}, bot)
    await bot.reply(ev_g, "hello")
    assert api.calls[-1][0] == "send_reply"
    assert api.calls[-1][1][0]["reply_id"] == 777
    await bot.reply(ev_p, "hello")
    assert api.calls[-1][0] == "send_private_message"
    payload = api.calls[-1][1][0]
    assert payload == {"user_id": 1, "message": "hello", "reply_id": 888}


# ---------------------------------------------------------------- audit4_adapters #12
@pytest.mark.asyncio
async def test_plugin_sdk_session_remember_and_context():
    from flowerie_sdk.gap_sdk import Conversation, SessionContext

    from src.plugins.action_ai_memory import AiMemoryActionsMixin

    api = RecordingApi(responses={"memory_update": {"ok": True}, "get_context": {"ok": True, "data": []}})
    bot = _make_bot_with_api(api)
    ctx = SessionContext(bot, user_id=456, group_id=123)
    assert ctx.remember("喜欢猫") == {"ok": True}
    payload = api.calls[-1][1][0]
    assert payload == {"user_id": 456, "group_id": 123, "content": "喜欢猫"}

    recorded = []

    class MemStub:
        async def append_memory_text(self, *args, **kwargs):
            recorded.append((args, kwargs))

    res = await AiMemoryActionsMixin._act_write_memory(
        SimpleNamespace(memory_manager=MemStub()), "p1", "write_memory", payload)
    assert res["ok"] is True and recorded

    with pytest.raises(ValueError):
        SessionContext(bot, group_id=123).remember("缺少 user_id")

    conv_ctx = Conversation(bot).session(123, user_id=456)
    assert conv_ctx.data["group_id"] == 123 and conv_ctx.data["user_id"] == 456
    conv_ctx.remember("群记忆")
    assert api.calls[-1][1][0]["content"] == "群记忆"
    tuple_ctx = Conversation(bot).session((123, 456))
    assert tuple_ctx.data["group_id"] == 123 and tuple_ctx.data["user_id"] == 456

    ctx2 = SessionContext(bot, user_id=1, group_id=123)
    result = await ctx2.context()
    assert result["ok"] is True
    assert api.calls[-1][0] == "get_context"
    assert api.calls[-1][1][0] == {"group_id": 123, "count": 10}


# ---------------------------------------------------------------- audit4_adapters #13 #14
def test_plugin_sdk_task_manager_async_callable_and_pause():
    from flowerie_sdk.gap_sdk import TaskHandle, TaskManager

    tm = TaskManager()

    async def job():
        return 42

    h1 = tm.submit("async_fn", job)
    assert h1.wait(timeout=2.0) == 42

    h2 = tm.submit("lambda_coro", lambda: job())
    assert h2.wait(timeout=2.0) == 42

    # 未开始任务的 pause/resume 仍然可用（TaskHandle 单元）
    handle = TaskHandle("pending", "pending")
    assert handle.pause()["ok"] is True
    status = handle.status()
    assert status["paused"] is True and status["started"] is False
    assert handle.resume()["ok"] is True
    assert handle.status()["paused"] is False

    # 已开始运行的任务无法被外部挂起：pause 明确拒绝，status 不虚报 paused
    started = threading.Event()

    async def slow():
        started.set()
        await asyncio.sleep(0.05)
        return "done"

    h3 = tm.submit("slow", slow())
    assert started.wait(2.0)
    paused = h3.pause()
    assert paused["ok"] is False and paused.get("paused") is not True
    status = h3.status()
    assert status["paused"] is False and status["started"] is True
    assert h3.wait(timeout=2.0) == "done"


# ---------------------------------------------------------------- audit4_adapters #8（src.sdk.permissions）
@pytest.mark.asyncio
async def test_middle_sdk_require_permission_enforces_checker():
    from src.sdk.errors import BotPermissionError
    from src.sdk.event import BotEvent
    from src.sdk.permissions import PermissionChecker, require_permission

    class Config:
        ADMIN_QQ_IDS = [10001]

    class Adapter:
        async def get_group_member(self, group_id, user_id):
            return {"role": "admin" if user_id == 3 else "member"}

    checker = PermissionChecker(config=Config(), adapter=Adapter())

    @require_permission("bot_admin", checker=checker)
    async def admin_only(event):
        return "ran"

    assert await admin_only(BotEvent({"kind": "message", "user_id": 10001})) == "ran"
    with pytest.raises(BotPermissionError):
        await admin_only(BotEvent({"kind": "message", "user_id": 999}))
    with pytest.raises(BotPermissionError):
        await admin_only(None)

    # 通过事件绑定的 bot 解析 checker
    fake_bot = SimpleNamespace(_permission=checker)

    @require_permission("group_admin")
    async def group_admin_only(event):
        return "ok"

    allowed_ev = BotEvent({"kind": "message", "group_id": 1, "user_id": 3}, bot=fake_bot)
    denied_ev = BotEvent({"kind": "message", "group_id": 1, "user_id": 4}, bot=fake_bot)
    assert await group_admin_only(allowed_ev) == "ok"
    with pytest.raises(BotPermissionError):
        await group_admin_only(denied_ev)
    assert group_admin_only.__flowerie_permission__ == "group_admin"
    with pytest.raises(ValueError):
        require_permission("bogus")


# ---------------------------------------------------------------- audit4_sdk #10
@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_ts_example_run_sh_guides_sdk_and_works_via_env(tmp_path):
    copied = tmp_path / "typescript_plugin"
    shutil.copytree(TS_EXAMPLE, copied)

    missing = _run_example_sh(copied, env=dict(os.environ))
    assert missing.returncode == 1
    assert "FLOWERIE_SDK_TS" in missing.stderr and "找不到 TypeScript SDK" in missing.stderr

    env = dict(os.environ, FLOWERIE_SDK_TS=str(ROOT / "sdk" / "typescript"))
    ok = _run_example_sh(copied, env=env)
    assert ok.returncode == 0, ok.stderr
    replies = [json.loads(line) for line in ok.stdout.splitlines() if line.strip()]
    assert replies and replies[0]["id"] == 1 and replies[0]["result"]["ok"] is True

    # README 方式 A：插件目录自带 sdk/typescript 副本也能启动
    shutil.copytree(ROOT / "sdk" / "typescript", copied / "sdk" / "typescript")
    bundled = _run_example_sh(copied, env={k: v for k, v in os.environ.items()
                                            if k != "FLOWERIE_SDK_TS"})
    assert bundled.returncode == 0, bundled.stderr
    bundled_replies = [json.loads(line) for line in bundled.stdout.splitlines() if line.strip()]
    assert bundled_replies and all(r["result"].get("ok") is True for r in bundled_replies)


# ---------------------------------------------------------------- audit4_sdk #12
@pytest.mark.skipif(not PY_EXAMPLE.is_dir(), reason="缺少 python 示例")
def test_python_example_mcp_demo_runs_without_sdk_copy(tmp_path):
    plugin_dir = tmp_path / "python_demo"
    shutil.copytree(PY_EXAMPLE, plugin_dir)
    proc = subprocess.Popen(
        [sys.executable, "-I", str(PY_RUNNER), "--dir", str(plugin_dir),
         "--entry", "plugin.py", "--plugin-id", "python_demo"],
        cwd=str(plugin_dir), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1)

    def call(msg_id, method, params=None, action_results=None):
        action_results = action_results or {}
        proc.stdin.write(json.dumps({"id": msg_id, "method": method,
                                     "params": params or {}}) + "\n")
        proc.stdin.flush()
        deadline = time.time() + 8
        while time.time() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], 0.2)
            if not ready:
                continue
            line = proc.stdout.readline()
            if not line:
                raise AssertionError("插件提前退出: " + proc.stderr.read())
            msg = json.loads(line)
            if msg.get("method") == "action":
                action = str((msg.get("params") or {}).get("action") or "")
                result = action_results.get(action, {"ok": True})
                proc.stdin.write(json.dumps({"id": msg["id"], "result": result}) + "\n")
                proc.stdin.flush()
                continue
            if msg.get("id") == msg_id:
                return msg
        raise AssertionError("等待响应超时")

    try:
        init = call(1, "initialize", {"context": {"plugin_id": "python_demo"}})
        assert init["result"]["ok"] is True
        servers = call(2, "hook", {"name": "mcp_demo", "args": ["servers"]}, {
            "mcp_server": {"ok": True, "servers": [
                {"name": "s1", "url": "http://example.test/mcp",
                 "auth": {"type": "token", "configured": True, "token": "SECRET"}}]}})
        result = servers["result"]["result"]
        assert result["ok"] is True
        assert result["servers"] == [
            {"name": "s1", "url": "http://example.test/mcp",
             "auth": {"type": "token", "configured": True}}]
        tools = call(3, "hook", {"name": "mcp_demo", "args": ["tools"]}, {
            "mcp_tools": {"ok": True, "tools": [{"server": "s1", "allowed_tools": ["a", "b"]}]}})
        assert tools["result"]["result"] == {
            "ok": True, "tools": [{"server": "s1", "allowed_tools": ["a", "b"]}]}
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
