"""插件侧 flowerie_sdk 库级测试（直接 import，不经协议）：wait_for/ask/confirm/select/
cool_down/args/schedule 装饰器/多媒体 Builder。"""
import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from flowerie_sdk import BotMessage, FlowerieBot, command
    from flowerie_sdk.bot import to_onebot
    from flowerie_sdk.event import BotEvent

# 由 autouse fixture 注入的模块级实例（运行时由 globals().update 绑定）
bot: Any = None


@pytest.fixture(autouse=True)
def _sdk_under_test():
    """按测试加载仓库 plugin_sdk，并在测试结束后恢复 sys.path / sys.modules（避免夹具副本被遮蔽）。"""
    sdk_root = str(Path(__file__).resolve().parents[1] / "plugin_sdk")
    saved_path = list(sys.path)
    saved_mods = {n: m for n, m in sys.modules.items()
                  if n == "flowerie_sdk" or n.startswith("flowerie_sdk.")}
    sys.path.insert(0, sdk_root)
    try:
        for name in list(sys.modules):
            if name == "flowerie_sdk" or name.startswith("flowerie_sdk."):
                del sys.modules[name]
        import flowerie_sdk  # noqa: F401
        import flowerie_sdk.bot as bot_mod
        from flowerie_sdk import BotMessage, FlowerieBot, command
        from flowerie_sdk.event import BotEvent
        globals().update({
            "BotMessage": BotMessage,
            "FlowerieBot": FlowerieBot,
            "command": command,
            "BotEvent": BotEvent,
            "to_onebot": bot_mod.to_onebot,
            "bot": FlowerieBot(),
        })
        yield
    finally:
        for name in list(sys.modules):
            if name == "flowerie_sdk" or name.startswith("flowerie_sdk."):
                del sys.modules[name]
        sys.modules.update(saved_mods)
        sys.path[:] = saved_path


class FakeApi:
    def __init__(self):
        self.sent = []

    def log(self, level, message):
        return {"ok": True}

    def matcher_register(self, matchers):
        return {"ok": True, "count": len(matchers)}

    def schedule_register(self, kind, when, name):
        return {"ok": True, "schedule_id": f"{name}:x"}

    def send_reply(self, payload):
        self.sent.append(payload)
        return {"ok": True, "message_id": 1}

    def send_message(self, payload):
        self.sent.append(payload)
        return {"ok": True, "message_id": 1}

    def kv_set(self, key, value):
        return {"ok": True}

    def random_int(self, low, high):
        return {"ok": True, "value": 7}

    def _dispatch(self, event, payload):
        return {"ok": True}


def _ev(text="hi", scope="group", user_id=1, group_id=2, message_id=5, kind="message"):
    return BotEvent({"kind": kind, "scope": scope, "user_id": user_id,
                     "group_id": group_id, "message_id": message_id, "text": text}, bot)


# ---------- 等待消息 / ask / confirm / select ----------
@pytest.mark.asyncio
async def test_wait_for_receives_and_timeout():
    bot._waiters.clear()
    task = asyncio.create_task(bot.wait_for(lambda e: e.text == "go", timeout=5))
    await asyncio.sleep(0.05)
    await bot.route({"kind": "message", "scope": "group", "user_id": 1,
                     "group_id": 2, "message_id": 9, "text": "go"})
    got = await asyncio.wait_for(task, timeout=1)
    assert got is not None and got.text == "go"
    # 超时
    t2 = asyncio.create_task(bot.wait_for(lambda e: e.text == "never", timeout=0.2))
    assert await asyncio.wait_for(t2, timeout=1.0) is None


# ---------- cool_down ----------
@pytest.mark.asyncio
async def test_cool_down():
    bot._cooldowns.clear()
    assert await bot.cool_down("k", 60) is True
    assert await bot.cool_down("k", 60) is False
    assert await bot.cool_down("k2", 0) is True     # 0 秒永不冷却


# ---------- args（shlex 拆分） ----------
@pytest.mark.asyncio
async def test_args_with_quotes():
    e = BotEvent({"kind": "message", "matched": {"name": "cmd", "args": 'a "b c" d'}}, bot)
    assert e.args == ["a", "b c", "d"]


# ---------- schedule 装饰器注册 ----------
@pytest.mark.asyncio
async def test_schedule_decorator_and_route():
    bot._schedules.clear()
    fired = []

    @bot.schedule(interval=60, name="job1")
    async def job1(event):
        fired.append(event.schedule_id if event else None)

    assert len(bot._schedules) == 1 and bot._schedules[0][0] == "job1"
    await bot.route_schedule({"name": "job1", "schedule_id": "s:1", "trigger": "interval"})
    assert fired == ["s:1"]


# ---------- 多媒体 Builder（插件侧） ----------
def test_plugin_message_multimedia():
    m = BotMessage("看！").at("all").image("http://a/i.png").video("http://a/v.mp4")
    assert m.has("video") and m.has("all") is False
    assert m.has("at") and m.at_list == ["all"]
    assert [k for k, _ in m] == ["text", "at", "image", "video"]


# ---------- 路由：匹配 handler（含 block 语义）与监听器（kind） ----------
@pytest.mark.asyncio
async def test_route_matched_and_listener_kind():
    api = FakeApi()
    bot.attach(api)

    @command("hi", block=True)
    async def hi(event):
        await event.reply("你好")

    ms = hi.__flowerie_matchers__
    bot._handlers = [(ms[0], hi)]  # 直接注入（模拟 register 收集后）
    await bot.route({"kind": "message", "scope": "group", "user_id": 1, "group_id": 2,
                     "message_id": 10, "text": "!hi",
                     "matched": [{"name": "hi", "kind": "command", "args": ""}]})
    assert api.sent and api.sent[-1]["reply_id"] == 10
    # listener kind（非 post_type）分发
    seen = []

    @bot.listen("notice", priority=1)
    async def notice_listener(event):
        seen.append(event.notice_kind)

    async def noop(event):
        return None

    await bot.route({"kind": "notice", "notice_kind": "group_increase", "scope": "group",
                     "user_id": 3, "group_id": 2, "message_id": 0, "text": ""})
    assert seen == ["group_increase"]
    bot._schedules.clear()


# ---------- v1.5：SDK 分组上下文与语义动作转发（FakeApi.call 记录） ----------
@pytest.mark.asyncio
async def test_group_context_semantic_forward():
    class CallApi:
        def __init__(self):
            self.calls = []

        def call(self, action, payload=None):
            self.calls.append((action, payload))
            return {"ok": True, "data": {}}

    bot = FlowerieBot()
    api = CallApi()
    bot.attach(api)
    g = bot.group(7)
    assert g.group_id == 7
    await g.whole_ban(True)
    await g.rename("新群名")
    await g.set_title(2, "队长")
    await g.pin(100)
    await g.config_set(welcome_text="欢迎")
    u = bot.user(9)
    await u.like()
    assert bot.me is not None
    await bot.me.profile(nickname="花璃")

    actions = [c[0] for c in api.calls]
    assert actions == ["group_whole_ban", "group_rename", "group_title", "pin",
                       "group_config_set", "like", "profile_set"]
    assert api.calls[2][1] == {"group_id": 7, "user_id": 2, "title": "队长"}
    # 顶层语义动作
    bot.tap(7, 9)
    bot.emoji(1, 2)
    bot.pin(5)
    bot.unpin(5)
    assert api.calls[-4][0] == "tap" and api.calls[-3][0] == "react"


@pytest.mark.parametrize(("action", "answer", "expected"), [
    ("confirm", "确定", True), ("select", "2", "second"), ("select", "香蕉", "second"),
    ("select", "²", None),
])
async def test_dialog_uses_reply_text(action, answer, expected):
    local = FlowerieBot()
    local.attach(FakeApi(), module={})
    event = BotEvent({"kind": "message", "scope": "group", "group_id": 2,
                      "user_id": 1, "message_id": 7}, local)
    call = local.confirm(event, "确认？") if action == "confirm" else local.select(
        event, "请选择", ["苹果", {"label": "香蕉", "answer": "second"}])
    task = asyncio.create_task(call)
    await asyncio.sleep(0)
    await local.route({"kind": "message", "scope": "group", "group_id": 2, "user_id": 1, "text": answer})
    assert await asyncio.wait_for(task, 1) == expected


async def test_matcher_args_belong_to_routed_event():
    local = FlowerieBot()
    local.attach(FakeApi(), module={})
    captured = []

    async def capture(event):
        captured.append(event)

    local._handlers = [({"name": name}, capture) for name in ("first", "second")]
    for name, args in [("first", '"one two"'), ("second", "three")]:
        await local.route({"kind": "message", "matched": [{"name": name, "args": args}]})
    assert [(ev.matcher_name, ev.args) for ev in captured] == [
        ("first", ["one two"]), ("second", ["three"])]


def test_plugin_merge_serializes_all_message_parts():
    extra = BotMessage().reply(25).video("v").voice("a").file("f", "报告").markdown("m")
    combined = BotMessage("附件").merge(extra)
    assert to_onebot(combined) == [
        {"type": "reply", "data": {"id": 25}}, {"type": "text", "data": {"text": "附件"}},
        *to_onebot(extra)[1:],
    ]


def test_rich_message_is_truthy_before_send():
    assert BotMessage().markdown("内容")


def test_sdk_long_kv_key_never_overwrites_prefix():
    from unittest.mock import Mock
    bot = FlowerieBot()
    bot._api = Mock()
    bot._api.kv_set.return_value = {"ok": True}
    key = "k" * 129
    bot.kv_set(key, "new")
    bot._api.kv_set.assert_called_once_with(key, "new")


def test_sdk_format_time_default_and_explicit_epoch(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr("time.time", lambda: 123456.0)
    bot = FlowerieBot()
    bot._api = Mock()
    bot._api.format_time.return_value = {"ok": True, "text": "ok"}
    bot.format_time()
    bot.format_time(0)
    assert [call.args[0] for call in bot._api.format_time.call_args_list] == [123456.0, 0]


def test_sdk_format_runner_defers_default_to_host():
    from src.plugins.runner.python_runner import PluginApi
    api = PluginApi(lambda action, payload: payload, "demo")
    assert api.format_time()["timestamp"] is None
    assert api.format_time(0)["timestamp"] == 0
