"""账号作用域运行时 + QQ 兼容视图单测（3.0 阶段一 wave 2）。

覆盖：
- 双账号同外部会话 ID 不串（上下文 / 冷却 / 预算逐条断言）；
- 预算按账号隔离；
- process_event 回执经原账号出站；
- 召唤判定（@ / 回复 bot / 名字唤起）与冷却闸门各分支；
- legacy_compat round-trip 与 as_qq_int 边界；
- 上下文容量与 TTL 容器行为对齐既有语义。

不做真机/真网络（[DOC] design.md §0）。sender 与 ai_call 均为注入的记录型桩。
"""
import time
import unittest
from types import SimpleNamespace

from src.adapters.proto import InternalEvent
from src.core.account_scope import AccountRouter, AccountScope
from src.core.legacy_compat import QQ_COMPAT_PLATFORM, as_qq_int, legacy_session_key
from src.identity.session import SessionKey


def make_config(**overrides):
    base = dict(
        CONTEXT_SIZE=300,
        USER_COOLDOWN=0,             # 默认关闭，冷却语义逐测试单独开
        BOT_COOLDOWN=0,
        MAX_CONSECUTIVE_REPLIES=99,  # 默认关闭连续惩罚，单独测试再开
        BOT_CONSECUTIVE_REPLY_COOLDOWN=60,
        DAILY_AI_CALL_BUDGET=1000,
        GROUP_DAILY_AI_CALL_BUDGET=300,
        USER_AI_CALL_MIN_INTERVAL=0,
        REPEAT_WINDOW=120,
        REPEAT_THRESHOLD=3,
        ANTI_SPAM_ENABLED=True,
        BOT_NICKNAME="花璃",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class RecordingSender:
    """满足 ScopeSender 协议的记录型出站桩。"""

    def __init__(self):
        self.group = []
        self.private = []

    async def send_group(self, session_key, message):
        self.group.append((session_key, message))
        return True

    async def send_private(self, session_key, message):
        self.private.append((session_key, message))
        return True


class FailingSender(RecordingSender):
    async def send_group(self, session_key, message):
        self.group.append((session_key, message))
        return False


def echo_ai(reply="回复内容"):
    async def _ai(user_message, context_text, scope):
        _ai.calls.append((scope.account_id, user_message, context_text))
        return reply

    _ai.calls = []
    return _ai


def make_event(**overrides):
    base = dict(
        kind="message",
        scope="group",
        scene="group",
        group_id=10001,
        actor_id=100,
        message_id=None,
        text="hello",
        is_mentioned=False,
        is_reply_to_bot=False,
    )
    base.update(overrides)
    return InternalEvent(**base)


def make_scope(account_id="acc_a", platform_id="qq", sender=None, config=None):
    return AccountScope(account_id, platform_id, sender or RecordingSender(),
                        config or make_config())


def group_key(account_id, external_id="10001"):
    return SessionKey(account_id, "group", external_id)


# ---------- 双账号同外部会话 ID 不串 ----------


class TestAccountIsolation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = make_config()
        self.scope_a = make_scope("acc_a", config=self.config)
        self.scope_b = make_scope("acc_b", config=self.config)  # 相同 external_id=10001

    def test_context_not_shared(self):
        key_a, key_b = group_key("acc_a"), group_key("acc_b")
        self.scope_a.policy.add_context(key_a, 100, "A 的消息")
        self.scope_b.policy.add_context(key_b, 100, "B 的消息")
        # 逐条断言：A 只有 A 的，B 只有 B 的，composite 键不同
        self.assertEqual(len(self.scope_a.policy.sessions), 1)
        self.assertEqual(len(self.scope_b.policy.sessions), 1)
        self.assertIn("acc_a|group|10001|", self.scope_a.policy.sessions)
        self.assertIn("acc_b|group|10001|", self.scope_b.policy.sessions)
        self.assertNotIn("acc_b|group|10001|", self.scope_a.policy.sessions)
        self.assertEqual([m["message"] for m in self.scope_a.policy.get_session_state(key_a).context],
                         ["A 的消息"])
        self.assertEqual([m["message"] for m in self.scope_b.policy.get_session_state(key_b).context],
                         ["B 的消息"])

    def test_user_cooldown_not_shared(self):
        key_a, key_b = group_key("acc_a"), group_key("acc_b")
        cfg = make_config(USER_COOLDOWN=3600)
        scope_a = make_scope("acc_a", config=cfg)
        scope_b = make_scope("acc_b", config=cfg)
        scope_a.policy.update_user_time(key_a, 100)
        self.assertFalse(scope_a.policy.can_user_reply(key_a, 100))
        # 同一用户、同一 external_id，在 B 账号不受 A 冷却影响
        self.assertTrue(scope_b.policy.can_user_reply(key_b, 100))

    def test_bot_cooldown_is_account_level(self):
        cfg = make_config(BOT_COOLDOWN=3600)
        scope_a = make_scope("acc_a", config=cfg)
        scope_b = make_scope("acc_b", config=cfg)
        scope_a.policy.record_bot_reply(group_key("acc_a"))
        self.assertFalse(scope_a.policy.can_bot_reply(group_key("acc_a")))
        # B 账号的回复节奏不被 A 的回复压制（原全局 bot 冷却的账号隔离版）
        self.assertTrue(scope_b.policy.can_bot_reply(group_key("acc_b")))

    def test_consecutive_reply_penalty_is_per_session(self):
        cfg = make_config(MAX_CONSECUTIVE_REPLIES=2, BOT_CONSECUTIVE_REPLY_COOLDOWN=60)
        scope = make_scope("acc_a", config=cfg)
        key1, key2 = group_key("acc_a", "10001"), group_key("acc_a", "10002")
        scope.policy.record_bot_reply(key1)
        scope.policy.record_bot_reply(key1)
        scope.policy.bot_last_reply = 0.0  # 抹掉账号级冷却，只看会话级惩罚
        self.assertFalse(scope.policy.can_bot_reply(key1))   # 会话 1 被 block
        self.assertTrue(scope.policy.can_bot_reply(key2))    # 会话 2 不受影响

    def test_budget_not_shared(self):
        cfg = make_config(DAILY_AI_CALL_BUDGET=1)
        scope_a = make_scope("acc_a", config=cfg)
        scope_b = make_scope("acc_b", config=cfg)
        allowed, reason = scope_a.policy.budget.check(group_key("acc_a"), 100)
        self.assertTrue(allowed)
        self.assertEqual((scope_b.policy.budget.peek(group_key("acc_b"), 100)), (True, ""))

    def test_recent_replies_not_shared(self):
        key_a, key_b = group_key("acc_a"), group_key("acc_b")
        self.scope_a.policy.add_recent_reply(key_a, "A 的回复")
        self.assertTrue(self.scope_a.policy.is_duplicate_reply(key_a, "A 的回复"))
        self.assertFalse(self.scope_b.policy.is_duplicate_reply(key_b, "A 的回复"))

    def test_processed_msg_ids_not_shared(self):
        key_a, key_b = group_key("acc_a"), group_key("acc_b")
        self.scope_a.policy.mark_processed(key_a, 42)
        self.assertTrue(self.scope_a.policy.is_processed(key_a, 42))
        self.assertFalse(self.scope_b.policy.is_processed(key_b, 42))


# ---------- ScopedBudget（账号隔离 + 三层口径对齐 BudgetManager） ----------


class TestScopedBudget(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.scope = make_scope("acc_a", config=self.config)
        self.key1 = group_key("acc_a", "10001")
        self.key2 = group_key("acc_a", "10002")

    def test_account_budget_exhaustion(self):
        scope = make_scope("acc_a", config=make_config(DAILY_AI_CALL_BUDGET=2))
        budget = scope.policy.budget
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.check(self.key1, 100), (False, "global"))

    def test_account_isolation_does_not_leak(self):
        cfg = make_config(DAILY_AI_CALL_BUDGET=1)
        scope_a = make_scope("acc_a", config=cfg)
        scope_b = make_scope("acc_b", config=cfg)
        key_a, key_b = group_key("acc_a"), group_key("acc_b")
        self.assertEqual(scope_a.policy.budget.check(key_a, 100), (True, ""))
        # A 耗尽不影响 B
        self.assertEqual(scope_b.policy.budget.check(key_b, 100), (True, ""))
        self.assertEqual(scope_a.policy.budget.peek(key_a, 100), (False, "global"))

    def test_session_level_budget(self):
        scope = make_scope("acc_a", config=make_config(GROUP_DAILY_AI_CALL_BUDGET=1))
        budget = scope.policy.budget
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.check(self.key1, 100), (False, "group"))
        # 同账号另一会话仍有自己的会话级额度
        self.assertEqual(budget.check(self.key2, 100), (True, ""))

    def test_user_interval_keyed_by_session(self):
        scope = make_scope("acc_a", config=make_config(USER_AI_CALL_MIN_INTERVAL=100))
        budget = scope.policy.budget
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.check(self.key1, 100), (False, "user"))
        # 同一用户在另一会话不受限（用户限速随 SessionKey 定位，[DOC] §6）
        self.assertEqual(budget.check(self.key2, 100), (True, ""))

    def test_peek_is_readonly(self):
        budget = self.scope.policy.budget
        self.assertEqual(budget.peek(self.key1, 100), (True, ""))
        self.assertEqual(budget.peek(self.key1, 100), (True, ""))
        self.assertEqual(budget.ai_budget_count, 0)
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.ai_budget_count, 1)

    def test_refund_restores_counts_and_user_interval(self):
        scope = make_scope("acc_a", config=make_config(USER_AI_CALL_MIN_INTERVAL=100))
        budget = scope.policy.budget
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        budget.refund(self.key1, 100)
        self.assertEqual(budget.ai_budget_count, 0)
        self.assertEqual(budget.session_ai_budget_count[self.key1.composite()], 0)
        # refund 同时恢复 check 之前的用户限速时间戳（不二次扣费语义）
        self.assertEqual(budget.check(self.key1, 100), (True, ""))

    def test_spend_and_rollover(self):
        budget = self.scope.policy.budget
        budget.spend(self.key1)
        budget.spend(self.key1)
        self.assertEqual(budget.ai_budget_count, 2)
        self.assertEqual(budget.session_ai_budget_count[self.key1.composite()], 2)
        budget.ai_budget_date = "2000-01-01"  # 模拟跨天
        self.assertEqual(budget.check(self.key1, 100), (True, ""))
        self.assertEqual(budget.ai_budget_count, 1)  # 跨天重置后重新计数

    def test_notify_state_is_per_session_and_rolls_over(self):
        budget = self.scope.policy.budget
        budget.budget_notified[self.key1.composite()] = "2000-01-01"
        budget._rollover_to_today()
        self.assertEqual(budget.budget_notified, {})


# ---------- 复读检测 / 重复回复（组合 RepeatDetector、按 session key 分桶） ----------


class TestRepeatAndDedup(unittest.TestCase):
    def setUp(self):
        self.scope = make_scope("acc_a", config=make_config(REPEAT_THRESHOLD=2, REPEAT_WINDOW=120))

    def test_repeat_bucketed_by_session_key(self):
        key1, key2 = group_key("acc_a", "10001"), group_key("acc_a", "10002")
        self.assertFalse(self.scope.policy.check_and_record_repeat(key1, "同样的话"))
        self.assertTrue(self.scope.policy.check_and_record_repeat(key1, "同样的话"))
        # 另一会话独立计数（RepeatDetector 按复合键分桶）
        self.assertFalse(self.scope.policy.check_and_record_repeat(key2, "同样的话"))
        self.assertTrue(self.scope.policy.check_and_record_repeat(key2, "同样的话"))

    def test_repeat_respects_existing_rules(self):
        key = group_key("acc_a")
        # 既有 RepeatDetector 规则：空内容 / 过短 / 斜杠指令不参与复读
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, ""))
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, "x"))
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, "/help"))
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, "/help"))
        # 超长内容不参与复读（沿用 RepeatDetector._MAX_TRACKED_CONTENT）
        long_text = "长" * 600
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, long_text))
        self.assertFalse(self.scope.policy.check_and_record_repeat(key, long_text))

    def test_duplicate_reply_semantics(self):
        key = group_key("acc_a")
        self.scope.policy.add_recent_reply(key, "今天天气真好")
        # 完全相同
        self.assertTrue(self.scope.policy.is_duplicate_reply(key, "今天天气真好"))
        # 字符集覆盖 ≥90% 且长度比 ≥0.5 → 判重（与 ContextManager 口径一致）
        self.assertTrue(self.scope.policy.is_duplicate_reply(key, "今天天气真好啊"))
        # 短句误杀保护：差异过大不判重
        self.assertFalse(self.scope.policy.is_duplicate_reply(key, "完全不同的另一句话"))


# ---------- 上下文容量 / TTL 容器 / 崩溃备份占位 ----------


class TestContextSemantics(unittest.TestCase):
    def setUp(self):
        self.scope = make_scope("acc_a", config=make_config(CONTEXT_SIZE=5))

    def test_context_capacity_and_eviction(self):
        key = group_key("acc_a")
        for i in range(25):
            self.scope.policy.add_context(key, 100, f"msg{i}")
        context = self.scope.policy.get_session_state(key).context
        self.assertEqual(len(context), 10)  # GroupState deque(maxlen=max(10, CONTEXT_SIZE))，
        # CONTEXT_SIZE=5 被既有语义兜底为 10（对齐 GroupState 的最小容量）
        self.assertEqual([m["message"] for m in context], [f"msg{i}" for i in range(15, 25)])

    def test_context_capacity_above_floor(self):
        scope = make_scope("acc_a", config=make_config(CONTEXT_SIZE=20))
        key = group_key("acc_a")
        for i in range(25):
            scope.policy.add_context(key, 100, f"msg{i}")
        context = scope.policy.get_session_state(key).context
        self.assertEqual(len(context), 20)
        self.assertEqual([m["message"] for m in context], [f"msg{i}" for i in range(5, 25)])

    def test_context_capacity_from_config_default(self):
        scope = make_scope("acc_a", config=make_config())  # CONTEXT_SIZE=300
        key = group_key("acc_a")
        for i in range(305):
            scope.policy.add_context(key, 100, f"m{i}")
        self.assertEqual(len(scope.policy.get_session_state(key).context), 300)

    def test_context_text_format_aligned(self):
        key = group_key("acc_a")
        self.scope.policy.add_context(key, 100, "你好", is_bot=False)
        self.scope.policy.add_context(key, 0, "你好呀", is_bot=True)
        text = self.scope.policy.get_context_text(key)
        self.assertIn("[1] 用户100: 你好", text)
        self.assertIn("[2] 机器人(花璃): 你好呀", text)

    def test_digest_checkpoint_head(self):
        key = group_key("acc_a")
        self.scope.policy.set_digest_checkpoint(key, "昨天聊了天气")
        text = self.scope.policy.get_context_text(key)
        self.assertTrue(text.startswith("[近期群聊摘要（既定背景，不用复述）]\n昨天聊了天气"))

    def test_snapshot_restore_roundtrip(self):
        key = group_key("acc_a")
        self.scope.policy.add_context(key, 100, "崩溃前消息")
        snapshot = self.scope.policy.snapshot()
        self.assertEqual(len(snapshot), 1)
        # 恢复进全新 scope（同账号）
        fresh = make_scope("acc_a", config=make_config(CONTEXT_SIZE=5))
        restored = fresh.policy.restore(snapshot)
        self.assertEqual(restored, 1)
        self.assertEqual([m["message"] for m in fresh.policy.get_session_state(key).context],
                         ["崩溃前消息"])
        # 非法 composite 跳过不抛
        self.assertEqual(fresh.policy.restore({"a|b|c": []}), 0)

    def test_processed_msg_ids_capacity(self):
        key = group_key("acc_a")
        for i in range(1005):
            self.scope.policy.mark_processed(key, i)
        self.assertEqual(len(self.scope.policy.get_session_state(key).processed_msg_ids), 1000)

    def test_user_last_time_ttl_container_semantics(self):
        # GroupState.user_last_time＝ExpiringMap(ttl=24h)，自治 TTL、不依赖外部清理循环
        key = group_key("acc_a")
        self.scope.policy.update_user_time(key, 100)
        state = self.scope.policy.get_session_state(key)
        self.assertTrue(state.user_last_time.contains("100"))
        self.assertLess(state.user_last_time.get_timestamp("100"), time.time() + 1)
        # 另一会话（同账号）拥有独立的 TTL 容器
        key2 = group_key("acc_a", "10002")
        self.assertFalse(self.scope.policy.get_session_state(key2).user_last_time.contains("100"))

    def test_prune_stale_sessions(self):
        key = group_key("acc_a")
        self.scope.policy.add_context(key, 100, "x")
        self.scope.policy.get_session_state(key).last_activity = time.time() - 90000
        self.assertEqual(self.scope.policy.prune_stale_sessions(), 1)
        self.assertEqual(self.scope.policy.sessions, {})


# ---------- AccountRouter 编排 ----------


class TestAccountRouter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = make_config()

    async def test_reply_goes_out_via_original_account_sender(self):
        sender_a, sender_b = RecordingSender(), RecordingSender()
        scope_a = AccountScope("acc_a", "qq", sender_a, self.config)
        scope_b = AccountScope("acc_b", "qq", sender_b, self.config)
        router = AccountRouter()
        ai = echo_ai("A 的回复")
        receipt = await router.process_event(
            scope_a, make_event(message_id=1, is_mentioned=True), ai_call=ai, config=self.config)
        # 回执 + 只进 A 的 sender，B 完全无感
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["account_id"], "acc_a")
        self.assertEqual(receipt["session_key"], "acc_a|group|10001|")
        self.assertEqual(len(sender_a.group), 1)
        self.assertEqual(sender_a.group[0][1], "A 的回复")
        self.assertEqual(sender_b.group, [])
        # B 账号作用域没有被 A 的事件产生任何会话状态
        self.assertEqual(scope_b.policy.sessions, {})
        # ai_call 拿到的是 A 的 scope
        self.assertEqual(ai.calls[0][0], "acc_a")

    async def test_summon_branches(self):
        router = AccountRouter()
        # @ 召唤
        receipt = await router.process_event(
            make_scope(), make_event(message_id=1, is_mentioned=True),
            ai_call=echo_ai(), config=self.config)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["reason"], "")
        # 回复 bot 召唤
        receipt = await router.process_event(
            make_scope(), make_event(message_id=2, is_reply_to_bot=True),
            ai_call=echo_ai(), config=self.config)
        self.assertTrue(receipt["ok"])
        # 名字唤起（BOT_NICKNAME，未 @）
        receipt = await router.process_event(
            make_scope(), make_event(message_id=3, text="花璃，你好"),
            ai_call=echo_ai(), config=self.config)
        self.assertTrue(receipt["ok"])
        # 未召唤 → 不回复
        ai = echo_ai()
        receipt = await router.process_event(
            make_scope(), make_event(message_id=4, text="大家在聊天"),
            ai_call=ai, config=self.config)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["reason"], "not_summoned")
        self.assertEqual(ai.calls, [])

    async def test_bot_cooldown_gate(self):
        cfg = make_config(BOT_COOLDOWN=3600)
        scope = make_scope(config=cfg)
        router = AccountRouter()
        # 名字唤起（非 @ 召唤）要过 bot 冷却
        r1 = await router.process_event(scope, make_event(message_id=1, text="花璃，在吗"),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r1["ok"])
        r2 = await router.process_event(scope, make_event(message_id=2, text="花璃，在吗"),
                                        ai_call=echo_ai(), config=cfg)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "bot_cooldown")
        # 明确召唤（@）绕过 bot 节流（is_summoned 语义）
        r3 = await router.process_event(scope, make_event(message_id=3, is_mentioned=True),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r3["ok"])

    async def test_user_cooldown_gate(self):
        cfg = make_config(USER_COOLDOWN=3600)
        scope = make_scope(config=cfg)
        router = AccountRouter()
        r1 = await router.process_event(scope, make_event(message_id=1, text="花璃，你好"),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r1["ok"])
        # 同一用户冷静期内再次名字唤起 → user_cooldown
        r2 = await router.process_event(scope, make_event(message_id=2, text="花璃，你好"),
                                        ai_call=echo_ai(), config=cfg)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "user_cooldown")
        # 召唤豁免用户冷却（message_router 同口径）
        r3 = await router.process_event(scope, make_event(message_id=3, is_mentioned=True),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r3["ok"])

    async def test_budget_gate_and_refund(self):
        cfg = make_config(DAILY_AI_CALL_BUDGET=1)
        scope = make_scope(config=cfg)
        router = AccountRouter()
        ai = echo_ai()
        r1 = await router.process_event(scope, make_event(message_id=1, is_mentioned=True),
                                        ai_call=ai, config=cfg)
        self.assertTrue(r1["ok"])
        r2 = await router.process_event(scope, make_event(message_id=2, is_mentioned=True),
                                        ai_call=ai, config=cfg)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "budget:global")
        self.assertEqual(len(ai.calls), 1)

    async def test_ai_error_refunds_budget(self):
        cfg = make_config(DAILY_AI_CALL_BUDGET=1)

        async def broken_ai(user_message, context_text, scope):
            raise RuntimeError("AI 挂了")

        scope = make_scope(config=cfg)
        router = AccountRouter()
        r1 = await router.process_event(scope, make_event(message_id=1, is_mentioned=True),
                                        ai_call=broken_ai, config=cfg)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["reason"], "ai_error")
        # 异常路径退预算：同一条消息重发（换 msg id）仍能扣这一次
        r2 = await router.process_event(scope, make_event(message_id=2, is_mentioned=True),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r2["ok"])

    async def test_empty_reply_refunds_budget(self):
        cfg = make_config(DAILY_AI_CALL_BUDGET=1)
        scope = make_scope(config=cfg)
        router = AccountRouter()
        r1 = await router.process_event(scope, make_event(message_id=1, is_mentioned=True),
                                        ai_call=echo_ai(None), config=cfg)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["reason"], "empty_reply")
        r2 = await router.process_event(scope, make_event(message_id=2, is_mentioned=True),
                                        ai_call=echo_ai(), config=cfg)
        self.assertTrue(r2["ok"])

    async def test_send_failure_receipt(self):
        scope = make_scope(sender=FailingSender())
        router = AccountRouter()
        receipt = await router.process_event(scope, make_event(message_id=1, is_mentioned=True),
                                             ai_call=echo_ai(), config=self.config)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["reason"], "send_failed")

    async def test_private_event_uses_private_channel(self):
        sender = RecordingSender()
        scope = AccountScope("acc_a", "qq", sender, self.config)
        router = AccountRouter()
        receipt = await router.process_event(
            scope,
            make_event(scope="private", scene="friend", group_id=None, actor_id=999,
                       message_id=1, is_mentioned=True, text="私聊你好"),
            ai_call=echo_ai(), config=self.config)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["session_key"], "acc_a|private|999|")
        self.assertEqual(len(sender.private), 1)
        self.assertEqual(sender.group, [])
        self.assertEqual(sender.private[0][0].conversation_type, "private")

    async def test_temp_session_mapping(self):
        scope = make_scope()
        router = AccountRouter()
        receipt = await router.process_event(
            scope,
            make_event(scope="private", scene="temp", group_id=None, actor_id=999,
                       message_id=1, is_mentioned=True),
            ai_call=echo_ai(), config=self.config)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["session_key"], "acc_a|temp|999|")

    async def test_duplicate_message_skipped(self):
        scope = make_scope()
        router = AccountRouter()
        ai = echo_ai()
        event = make_event(message_id=77, is_mentioned=True)
        await router.process_event(scope, event, ai_call=ai, config=self.config)
        receipt = await router.process_event(scope, event, ai_call=ai, config=self.config)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["reason"], "duplicate")
        self.assertEqual(len(ai.calls), 1)

    async def test_unhandled_event_kinds_return_none(self):
        scope = make_scope()
        router = AccountRouter()
        self.assertIsNone(await router.process_event(
            scope, make_event(kind="notice", notice_kind="poke"), ai_call=echo_ai(),
            config=self.config))
        # 无法定位会话（群消息缺 group_id）
        self.assertIsNone(await router.process_event(
            scope, make_event(group_id=None), ai_call=echo_ai(), config=self.config))
        # 缺 actor
        self.assertIsNone(await router.process_event(
            scope, make_event(actor_id=None, message_id=1), ai_call=echo_ai(),
            config=self.config))
        # 空会话范围
        self.assertIsNone(await router.process_event(
            scope, make_event(scope="", scene=""), ai_call=echo_ai(), config=self.config))

    async def test_internal_error_receipt_does_not_raise(self):
        class BadSender(RecordingSender):
            async def send_group(self, session_key, message):
                raise RuntimeError("出站炸了")

        scope = AccountScope("acc_a", "qq", BadSender(), self.config)
        router = AccountRouter()
        # scope.send 内部兜底 → send_failed 回执
        receipt = await router.process_event(scope, make_event(message_id=1, is_mentioned=True),
                                             ai_call=echo_ai(), config=self.config)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["reason"], "send_failed")

    async def test_empty_text_summoned_gets_fallback_prompt(self):
        calls = []

        async def capture_ai(user_message, context_text, scope):
            calls.append(user_message)
            return "收到"

        scope = make_scope()
        router = AccountRouter()
        receipt = await router.process_event(
            scope, make_event(message_id=1, is_mentioned=True, text=""),
            ai_call=capture_ai, config=self.config)
        self.assertTrue(receipt["ok"])
        self.assertEqual(calls[0], "用户刚刚@了你，但没有说话。")

    async def test_reply_records_context_and_recent_reply(self):
        scope = make_scope()
        router = AccountRouter()
        await router.process_event(scope, make_event(message_id=1, is_mentioned=True,
                                                     text="你好"), ai_call=echo_ai("哈喽"),
                                   config=self.config)
        state = scope.policy.get_session_state(group_key("acc_a"))
        context = list(state.context)
        self.assertEqual(len(context), 2)  # 用户消息 + bot 回复
        self.assertFalse(context[0]["is_bot"])
        self.assertTrue(context[1]["is_bot"])
        self.assertEqual(context[1]["message"], "哈喽")
        self.assertTrue(scope.policy.is_duplicate_reply(group_key("acc_a"), "哈喽"))

    async def test_context_entries_truncated_to_200(self):
        # 用户消息进工作上下文截断到 200 字符（与 message_router 的 full_text[:200] 一致）
        scope = make_scope()
        router = AccountRouter()
        await router.process_event(scope, make_event(message_id=1, is_mentioned=True,
                                                     text="字" * 300),
                                   ai_call=echo_ai("短"), config=self.config)
        state = scope.policy.get_session_state(group_key("acc_a"))
        user_entry = [m for m in state.context if not m["is_bot"]][0]
        self.assertEqual(len(user_entry["message"]), 200)


# ---------- legacy_compat（QQ 兼容视图） ----------


class TestLegacyCompat(unittest.TestCase):
    def test_group_round_trip(self):
        key = legacy_session_key("acc_qq_default", 123456)
        self.assertEqual(key.account_id, "acc_qq_default")
        self.assertEqual(key.conversation_type, "group")
        self.assertEqual(key.external_id, "123456")  # 数字群号 → external_id 字符串
        self.assertEqual(SessionKey.from_composite(key.composite()), key)

    def test_private_view(self):
        key = legacy_session_key("acc_qq_default", 999, conversation_type="private")
        self.assertEqual(key.conversation_type, "private")
        self.assertEqual(key.external_id, "999")
        self.assertEqual(key.composite(), "acc_qq_default|private|999|")

    def test_invalid_conversation_type_rejected(self):
        with self.assertRaises(ValueError):
            legacy_session_key("acc_qq_default", 1, conversation_type="channel_group")

    def test_leading_zero_preserved_as_string(self):
        key = legacy_session_key("acc_a", "001234")  # 字符串群号保留前导零
        self.assertEqual(key.external_id, "001234")
        # 兼容视图只读换算：能转 int 才转，存储语义不变
        self.assertEqual(as_qq_int(key.external_id), 1234)

    def test_as_qq_int_edges(self):
        self.assertEqual(as_qq_int("123"), 123)
        self.assertEqual(as_qq_int(123), 123)
        self.assertEqual(as_qq_int("  456 "), 456)  # 与 as_int 的 strip 语义一致
        self.assertIsNone(as_qq_int("abc"))
        self.assertIsNone(as_qq_int(""))
        self.assertIsNone(as_qq_int(None))
        self.assertIsNone(as_qq_int(True))   # bool 不当 QQ 号
        self.assertIsNone(as_qq_int(12.5))   # 非整型浮点拒绝

    def test_platform_constant(self):
        self.assertEqual(QQ_COMPAT_PLATFORM, "qq")


if __name__ == "__main__":
    unittest.main()


def test_group_rejection_preserves_other_session_budget():
    scope = make_scope("acc_a", config=make_config(DAILY_AI_CALL_BUDGET=2, GROUP_DAILY_AI_CALL_BUDGET=1))
    first, second = group_key("acc_a", "1"), group_key("acc_a", "2")
    budget = scope.policy.budget
    assert budget.check(first, 100) == (True, "")
    assert budget.check(first, 100) == (False, "group")
    assert budget.check(second, 100) == (True, "")
    assert budget.ai_budget_count == 2


def test_active_session_survives_idle_pruning():
    policy = make_scope("acc_a").policy
    key = group_key("acc_a")
    policy.get_session_state(key).last_activity = 0
    policy.add_context(key, 100, "active")
    assert policy.prune_stale_sessions() == 0


def test_zero_scoped_context_limit_omits_chat_history():
    policy = make_scope("acc_a").policy
    key = group_key("acc_a")
    policy.add_context(key, 100, "history")
    assert policy.get_context_text(key, max_messages=0) == ""
