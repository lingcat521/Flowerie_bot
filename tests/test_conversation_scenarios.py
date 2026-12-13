"""基于真实路由、提示词、SQLite 和临时目录的对话场景。网络出口用替身记录。"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.core.command_handler import CommandHandler
from src.core.conversation import active_candidates, follow_up
from src.core.reply_guard import mention_gate_allows
from src.models import GroupMessage, GroupState
from src.repositories.base import MemoryNote
from src.repositories.meme_knowledge_repository import MemeKnowledgeRepository
from src.repositories.sticker_repository import StickerRepository
from src.services.ai_tools import AiToolRegistry
from src.services.meme_knowledge_manager import MemeKnowledgeManager
from src.services.memory_manager import MemoryManager
from src.services.prompt_builder import build_system_prompt
from src.services.reply_parser import parse_reply_content
from src.services.sticker_manager import StickerManager
from tests.test_private_chat_router import _group_event, _private_event, build_private_router
from tests.test_profile_manager import _service
from tests.test_router_regression import FakeSender, build_router, make_config


@pytest.fixture
def memory():
    manager = MemoryManager(":memory:")
    yield manager
    manager.close()


@pytest.fixture
def glossary(tmp_path):
    manager = MemeKnowledgeManager(MemeKnowledgeRepository(str(tmp_path / "knowledge.db")))
    yield manager
    manager.close()


def note(memory, text, uid=456, gid=123, created=0):
    return memory.repository.insert_note(MemoryNote(text=text, user_id=uid, group_id=gid, created_at=created))


async def test_group_request_reaches_prompt_with_real_speaker(memory):
    router, cfg, ai, _, _ = build_router()
    note(memory, "爱喝茉莉茶")
    note(memory, "别人喝红茶", uid=789)
    router.profile_service = Mock()
    router.profile_service.build_context_block.return_value = "爱喝茶"
    await router.process_event(_group_event("花璃，我喝什么茶"))
    kw = ai.last_kwargs
    assert (kw["user_id"], kw["group_id"]) == (456, 123)
    router.profile_service.build_context_block.assert_called_once_with(123, user_id=456)
    _, prompt = build_system_prompt(cfg, memory, kw["user_message"], kw["context"],
                                    kw["user_id"], kw["group_id"], "", False)
    assert "茉莉茶" in prompt and "别人喝红茶" not in prompt


async def test_private_turn_uses_negative_namespace(memory):
    router, cfg, ai, _, _ = build_private_router()
    note(memory, "私聊偏好", gid=-456)
    note(memory, "群内偏好")
    await router.process_event(_private_event("偏好"))
    kw = ai.last_kwargs
    assert kw["group_id"] == -456
    _, prompt = build_system_prompt(cfg, memory, "偏好", "", 456, kw["group_id"], "", False)
    assert "私聊偏好" in prompt and "群内偏好" not in prompt


@pytest.mark.parametrize("gid,options", [
    (123, {"MEMORY_DISABLED_GROUPS": [123]}),
    (-456, {"PRIVATE_CHAT_MEMORY_ENABLED": False}),
    (123, {"MEMORY_ENABLED": False}),
])
async def test_disabled_memory_excludes_all_recall_channels(memory, gid, options):
    router, cfg, ai, _, _ = build_router(make_config(AI_MEMORY_ENABLED=True, **options))
    router.blossom_memory = SimpleNamespace(search=AsyncMock(return_value="语义内容"))
    router.profile_service = Mock()
    await router.guarded_chat(gid, 456, user_message="我上次说了什么", context="")
    router.blossom_memory.search.assert_not_awaited()
    router.profile_service.build_context_block.assert_not_called()
    assert ai.last_kwargs["group_id"] == gid
    note(memory, "个人内容", gid=gid)
    _, prompt = build_system_prompt(cfg, memory, "我上次说了什么", "", 456, gid, "", False,
                                    retrieved_memory="语义内容", profile_context="画像内容")
    assert all(s not in prompt for s in ("个人内容", "语义内容", "画像内容", "记忆输出格式"))
    tools = AiToolRegistry(cfg, memory_manager=memory)
    tools.bind_context(gid, 456)
    assert not json.loads(await tools.call_tool("memory_recall", {}))["ok"]


def test_recall_prioritizes_current_relevant_facts_within_budget(memory):
    note(memory, "曾经喝茉莉茶", gid=124)
    old = note(memory, "已经不喝茉莉茶")
    memory.repository.expire_note(old)
    note(memory, "爱喝茉莉茶")
    for i in range(30):
        note(memory, f"喜欢电影第{i}部", created=i + 1)
    memory.repository.kv_set(456, 123, "茶具", "白瓷")
    text = memory.recall_for_message(456, 123, "茉莉茶用哪套茶具", max_notes=2, max_length=20)
    assert "爱喝茉莉茶" in text and "茶具: 白瓷" in text
    assert len(text) <= 20 and "曾经" not in text and "不喝" not in text
    assert memory.recall_for_message(456, 123, "茉莉茶", max_length=2) == ""


def test_profile_window_includes_current_speaker(tmp_path):
    svc = _service(tmp_path, PROFILE_MAX_MEMBERS=1)
    try:
        for uid, nick in [(456, "最早发言者"), (789, "刚刚发言者")]:
            svc.store.upsert(123, uid, nick, {"traits": {"text": "安静", "ts": time.time()}})
        block = svc.build_context_block(123, user_id=456)
        assert "最早发言者" in block and "刚刚发言者" not in block
    finally:
        svc.store.close()


def test_long_chat_keeps_topic_checkpoint_and_recent_lines():
    router, *_ = build_router(make_config(MAX_AI_INPUT_CHARS=500))
    cm = router.policy_engine.context
    cm.set_digest_checkpoint(1, "上周约定去旅行")
    cm.add_context(1, 1, "博物馆周二闭馆")
    for i in range(35):
        cm.add_context(1, 2, f"无关话题{i}" + "。"*15)
    cm.add_context(1, 1, "博物馆什么时候开")
    text = cm.get_context_text(1)
    assert len(text) <= 500 and "上周约定" in text and "无关话题34" in text
    assert text.index("周二闭馆") < text.index("博物馆什么时候开")


@pytest.mark.parametrize("text,expected", [
    ("我好累", "感受"), ("这次编译失败了", "可验证"), ("那如果不行呢", "追问"),
    ("你还记得我吗", "当前发言人"), ("这两个怎么选", "取舍"),
])
def test_prompt_intent_uses_only_current_message(text, expected):
    _, prompt = build_system_prompt(make_config(), None, text, "这里有个报错", 456, 123, "", False)
    assert expected in prompt.split("【本轮回复建议】")[-1]


@pytest.mark.parametrize("speaker,interrupted,only_at,expected_calls", [
    (456, False, False, 2), (789, False, False, 1),
    (456, True, False, 1), (456, False, True, 1),
])
async def test_natural_follow_up_respects_addressing(speaker, interrupted, only_at, expected_calls):
    router, cfg, ai, *_ = build_router(make_config(ANTI_SPAM_ENABLED=False, USER_AI_CALL_MIN_INTERVAL=0))
    router.policy_engine.should_reply_by_context = lambda gid: False
    await router.process_event(_group_event("花璃，你看这个"))
    cfg.ONLY_REPLY_WHEN_AT = only_at
    ai.reply = "因为它过期了"
    if interrupted:
        await router.process_event(_group_event("先聊别的", uid=789, mid=2))
    await router.process_event(_group_event("为什么", uid=speaker, mid=3))
    assert ai.calls == expected_calls


def test_follow_up_expires_and_ignores_unanswered_turns():
    state = GroupState()
    state.context.extend([{"time": 100, "is_bot": True, "answered_user": 1},
                          {"message": "为什么", "user_id": 1}])
    assert follow_up(state, 1, "为什么", 190)
    assert not follow_up(state, 1, "为什么", 191)
    del state.context[0]["answered_user"]
    assert not follow_up(state, 1, "为什么", 101)


@pytest.mark.parametrize("flags", [{"has_at_others": True}, {"has_reply_to_other": True}, {}])
def test_avoid_interruption_even_if_context_roll_passes(flags):
    router, *_ = build_router()
    router.policy_engine.should_reply_by_context = lambda gid: True
    text = "这个答案是什么" if flags else "不用回复了"
    assert not router._should_reply(GroupMessage(1, 2, 3, text, [], 0, clean_text=text, **flags))


def test_active_selection_ignores_private_stale_directed_and_closed():
    groups = {}
    for gid, text, age in [(-456, "求助", 40), (1, "晚安", 40), (2, "求助", 2000),
                           (3, "没错", 5), (4, "可以吗", 40), (5, "有人知道吗", 40),
                           (6, "一起玩", 40), (7, "机器人说话", 40)]:
        state = groups[gid] = GroupState()
        state.context.append(dict(message=text, time=5000-age, user_id=1, is_bot=gid == 7, directed=gid == 4))
    ids, weights = active_candidates(groups, None, 5000)
    assert ids == [5, 6] and weights[0] > weights[1]
    assert active_candidates(groups, [6, 99], 5000)[0] == [6]


async def test_active_draft_discarded_if_people_resume():
    router, _, _, sender, _ = build_router(make_config(NIGHT_SILENCE_START=0, NIGHT_SILENCE_END=0))
    router.global_state.ws_connected = True
    router.policy_engine.add_context(123, 456, "有没有人知道")
    turn = router.policy_engine.groups[123].context[-1]

    async def produce(*a, **kw):
        router.policy_engine.add_context(123, 789, "解决了")
        return "来迟的回复", None, False

    router.guarded_chat = produce
    await router._do_active_chat(123, turn)
    assert router.policy_engine.groups[123].context[-1]["message"] == "解决了"
    assert not sender.sent


@pytest.mark.parametrize("hour,allowed", [(22, True), (23, False), (0, False), (7, True)])
def test_overnight_quiet_and_zero_probability(monkeypatch, hour, allowed):
    from src.core import active_chat_manager as mod
    router, cfg, *_ = build_router(make_config(NIGHT_SILENCE_START=23, NIGHT_SILENCE_END=7,
                                                ACTIVE_CHAT_PROBABILITY=1.0))
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: 100000,
                        localtime=lambda _: SimpleNamespace(tm_hour=hour)))
    monkeypatch.setattr(mod.random, "random", lambda: 0)
    assert router.policy_engine.should_active_chat(1) is allowed
    cfg.ACTIVE_CHAT_PROBABILITY = 0
    assert not router.policy_engine.should_active_chat(1)
    assert not mention_gate_allows(make_config(MENTION_REPLY_GATE_ENABLED=True, REPLY_PROBABILITY=0))


async def test_repeat_counts_different_speakers_only():
    router, _, _, sender, _ = build_router()
    router.policy_engine.should_reply_by_context = lambda gid: False
    for mid, uid in enumerate([1, 1, 1, 2, 3, 4], 1):
        await router.process_event(_group_event("好耶", uid=uid, mid=mid))
        assert len(sender.sent) == int(mid >= 5)


async def test_knowledge_longest_nonoverlapping_and_manual_edit(glossary, memory):
    glossary.add_knowledge(123, "电子宠物", "自动生成的冗长旧解释")
    glossary.add_knowledge(123, "电子宠物", "群机器人", source="manual")
    glossary.add_knowledge(123, "电子宠物", "又一条更长的自动摘要绝不应该覆盖手改")
    glossary.add_knowledge(123, "宠物", "小动物", confidence="low")
    assert glossary.build_context_block(123, "我的电子宠物") == "- 电子宠物：群机器人"
    assert len(glossary.retrieve_matches(123, "宠物和电子宠物")) == 2
    assert not glossary.retrieve_matches(123, "宠物", max_items=0)
    sender = FakeSender()
    cmd = CommandHandler(make_config(), sender, memory, meme_manager=glossary)
    assert await cmd.handle("/梗 宠物和电子宠物", 456, 123)
    assert "待确认" in sender.sent[-1][1] and "群机器人" in sender.sent[-1][1]
    assert await cmd.handle("/meme 电子宠物", 456, 999)
    assert "群机器人" not in sender.sent[-1][1]


async def test_memory_command_search_excludes_expired(memory):
    expired = note(memory, "Python 旧偏好")
    memory.repository.expire_note(expired)
    note(memory, "Python 新偏好")
    note(memory, "喜欢茶")
    sender = FakeSender()
    cmd = CommandHandler(make_config(), sender, memory)
    await cmd.handle("/memory Ｐｙｔｈｏｎ", 456, 123)
    assert "新偏好" in sender.sent[-1][1] and "旧偏好" not in sender.sent[-1][1]
    assert "喜欢茶" not in sender.sent[-1][1]


@pytest.fixture
def stickers(tmp_path):
    repo = StickerRepository(str(tmp_path / "images.db"))
    cfg = make_config(STICKER_COOLDOWN=60, STICKER_ENABLED=True, STICKER_DIR=str(tmp_path),
                      STICKER_MAX_LIST=1, STICKER_REPLY_PROBABILITY=1)
    for name, digest, desc in [("a", "1", "抱抱安慰"), ("copy", "1", "抱抱安慰"),
                               ("b", "2", "抱抱安慰"), ("c", "3", "哈哈大笑嘲笑")]:
        path = tmp_path / (name + ".png")
        path.write_bytes(digest.encode())
        repo.upsert(digest, path.name, str(path), description=desc)
    mgr = StickerManager(cfg, repo, None)
    yield mgr
    mgr.close()


async def test_emotion_filter_dedup_rotation_and_failed_delivery(stickers):
    choices = stickers.recommend(123, "今天好难过", 10)
    assert {row["file_hash"] for row in choices} == {"1", "2"} and len(choices) == 2
    assert not stickers.recommend(123, "编译失败", 1)
    assert not stickers.recommend(123, "随便聊聊", 1, automatic=True)
    sender = SimpleNamespace(send_group_message_with_image=AsyncMock(side_effect=[False, True]))
    path = choices[0]["file_path"]
    assert not await stickers.deliver(sender, 123, None, path)
    assert stickers.can_send(123)
    assert await stickers.deliver(sender, 123, None, path)
    assert not stickers.suggest_for_message(123, "今天好难过")
    stickers._cooldown.delete(123)
    assert stickers.recommend(123, "今天好难过", 1)[0]["file_path"] != path
    assert stickers.recommend(999, "今天好难过", 1)[0]["file_path"] == path


async def test_sticker_only_reply_no_retry_or_fallback(stickers):
    router, cfg, ai, sender, _ = build_router(stickers.config)
    router.sticker_manager = stickers
    sender.send_group_message_with_image = AsyncMock(return_value=True)
    ai.reply, _ = parse_reply_content("[STICKER:c.png]", cfg)
    event = _group_event("哈哈")
    event["message"].append({"type": "at", "data": {"qq": str(cfg.BOT_QQ)}})
    await router.process_event(event)
    assert ai.calls == 1 and not sender.sent
    assert "可用表情包" not in ai.last_kwargs["user_message"]
    sender.send_group_message_with_image.assert_awaited_once()


async def test_concurrent_image_reservation_released_on_cancel(stickers):
    entered = asyncio.Event()

    async def blocked(*args):
        entered.set()
        await asyncio.Event().wait()

    sender = SimpleNamespace(send_group_message_with_image=blocked)
    task = asyncio.create_task(stickers.deliver(sender, 123, None, "a.png"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    try:
        assert not await stickers.deliver(sender, 123, None, "b.png")
        assert stickers.can_send(999)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stickers.can_send(123)


@pytest.mark.parametrize("old,new,duplicate", [
    ("你说我", "我说你", False), ("可以", "不可以", False),
    ("周五见", "周五见呀！", True), ("要1份", "要11份", False),
    ("这很简单", "这很简单？", False), ("下午三点", "下午三点半", False),
])
def test_dedup_preserves_meaning(old, new, duplicate):
    router, *_ = build_router()
    router.policy_engine.add_recent_reply(1, old)
    assert router.policy_engine.is_duplicate_reply(1, new) is duplicate


async def test_duplicate_intro_does_not_swallow_new_answer():
    from src.core.reply_splitter import SplitSegments
    router, _, _, sender, _ = build_router()
    router.policy_engine.add_recent_reply(1, "可以")
    assert await router._dispatch_group_reply(SplitSegments(["可以", "但是周二闭馆"]), 1, summoned=True)
    assert sender.sent[-1] == (1, "但是周二闭馆")


def test_indirect_food_question_prioritizes_limits(memory):
    note(memory, "不吃辣")
    note(memory, "喜欢吃火锅", created=10)
    for i in range(5):
        note(memory, "喜欢读书" + str(i), created=i + 100)
    assert memory.recall_for_message(456, 123, "午饭吃什么", max_notes=1) == "不吃辣"
    assert len(memory.recall_for_message(456, 123, "嗨").split("；")) <= 2


async def test_at_only_blocks_group_chorus():
    router, _, ai, sender, _ = build_router(make_config(ONLY_REPLY_WHEN_AT=True))
    for i in range(1, 5):
        await router.process_event(_group_event("今天开心", uid=i, mid=i))
    assert not sender.sent and not ai.calls


async def test_sticker_followed_by_short_question(stickers):
    router, cfg, ai, sender, _ = build_router(stickers.config)
    cfg.ANTI_SPAM_ENABLED = False
    cfg.USER_AI_CALL_MIN_INTERVAL = 0
    router.sticker_manager = stickers
    router.policy_engine.should_reply_by_context = lambda gid: False
    sender.send_group_message_with_image = AsyncMock(return_value=True)
    ai.reply, _ = parse_reply_content("真的呀 [STICKER:c.png]", cfg)
    await router.process_event(_group_event("花璃，哈哈"))
    ai.reply = "因为下雪啦"
    await router.process_event(_group_event("为什么", mid=5))
    assert sender.sent[-1][1] == "因为下雪啦" and ai.calls == 2


async def test_disabled_memory_does_not_leave_next_group_tools_disabled(memory):
    cfg = make_config(AI_MEMORY_ENABLED=True, MEMORY_DISABLED_GROUPS=[123], USER_AI_CALL_MIN_INTERVAL=0)
    router, _, ai, *_ = build_router(cfg)
    router.ai_tools = AiToolRegistry(cfg, memory_manager=memory)
    await router.guarded_chat(123, 456, user_message="还记得吗", context="")
    assert not ai.last_kwargs.get("tools")
    await router.guarded_chat(789, 456, user_message="还记得吗", context="")
    assert any(tool["function"]["name"] == "memory_recall" for tool in ai.last_kwargs["tools"])


def test_large_sticker_catalog_has_separate_budget(stickers):
    stickers.config.MAX_AI_INPUT_CHARS = 500
    stickers.config.STICKER_MAX_LIST = 50
    assert 0 < len(stickers.suggest_for_message(123, "抱抱")) <= 125


def test_participation_rate_favors_open_questions_without_breaking_ceiling(monkeypatch):
    router, cfg, *_ = build_router()
    cm = router.policy_engine.context
    monkeypatch.setattr("random.random", lambda: 0.03)
    for i in range(4):
        cm.add_context(123, i % 2 + 1, "正在讨论")
    assert not cm.should_reply_by_context(123)
    cm.add_context(123, 1, "有人知道吗")
    assert cm.should_reply_by_context(123)
    cfg.PROACTIVE_MESSAGE_MAX_PROBABILITY = 0.02
    assert not cm.should_reply_by_context(123)


async def test_active_generation_cannot_cross_into_quiet_window():
    router, cfg, _, sender, _ = build_router(make_config(NIGHT_SILENCE_START=0, NIGHT_SILENCE_END=0))
    router.global_state.ws_connected = True
    router.policy_engine.add_context(123, 456, "有人知道吗")
    turn = router.policy_engine.groups[123].context[-1]

    async def produce(*a, **kw):
        cfg.NIGHT_SILENCE_END = 24
        return "回复", None, False

    router.guarded_chat = produce
    await router._do_active_chat(123, turn)
    assert cfg.NIGHT_SILENCE_END == 24 and not sender.sent
