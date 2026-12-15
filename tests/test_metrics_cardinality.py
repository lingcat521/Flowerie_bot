"""Metrics cardinality 审计（第三轮十三节）：
禁止把 group_id / user_id / message_id / trace_id 作为 label。"""
from src.utils.metrics import registry
from tests.test_router_regression import build_router


def test_no_high_cardinality_labels_in_export():
    """真实触发带 label 的生产路径后，导出必须含 label 块且无高基数身份值。"""
    import asyncio
    import re

    from tests.test_router_regression import make_config as mkcfg

    # 触发 rejected_messages_total{reason="whitelist"}（带恶意大数字 ID，若泄漏为 label 会被抓出）
    router, _config, _ai, _sender, _mm = build_router(mkcfg(ALLOWED_GROUP_IDS=[1]))
    event = {
        "post_type": "message", "message_type": "group", "sub_type": "normal",
        "group_id": 12345678, "user_id": 87654321, "message_id": 99999999,
        "time": 1700000000,
        "message": [{"type": "text", "data": {"text": "hello"}}],
    }
    asyncio.run(router.process_event(event))

    text = registry.export_text()
    label_blocks = re.findall(r'\{[^}]*\}', text)
    assert label_blocks, "导出中没有任何 label 块——门禁未覆盖带标签指标"
    assert 'rejected_messages_total{reason="whitelist"}' in text
    joined = " ".join(label_blocks)
    # 不允许出现 5~12 位纯数字（QQ/群号）
    assert not re.search(r'="\d{5,12}"', joined), f"发现高基数 label: {joined[:200]}"
    # 身份字段不得成为 label 名
    for forbidden in ("group_id", "user_id", "message_id", "trace_id", "account_id"):
        assert f"{forbidden}=" not in joined, f"发现身份字段 label: {forbidden}"
    pairs = re.findall(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"', joined)
    assert pairs, "label 块中未解析到任何 name=value"
    for name, value in pairs:
        assert not re.fullmatch(r"\d{5,12}", value), f"高基数 label {name}={value!r}"
    # 元测试：守卫正则在隔离 registry 上确实能发现数字 label
    from src.utils.metrics import MetricsRegistry
    isolated = MetricsRegistry()
    isolated.counter("probe_total", "probe", ["who"]).inc({"who": "123456"})
    probe_text = isolated.export_text()
    assert re.search(r'="\d{5,12}"', probe_text), "高基数守卫正则失效"


async def test_ai_metrics_distinguish_logical_vs_attempts():
    """ai_requests_total（逻辑）与 ai_attempts_total（HTTP 尝试）分层统计。"""
    import asyncio as aio

    from tests.test_router_regression import make_config as mkcfg

    router, config, ai, sender, mm = build_router(mkcfg(AI_MAX_RETRIES=2))

    class Flaky:
        def __init__(self):
            self.calls = 0

        async def chat_once(self, **kwargs):
            self.calls += 1
            if self.calls < 3:
                return None, None
            return "ok", None

    router.ai_client = Flaky()
    orig_sleep = aio.sleep

    async def fake_sleep(*a, **k):
        return None

    before = registry.snapshot()
    aio.sleep = fake_sleep
    try:
        reply, mem, denied = await router.guarded_chat(123, 456, user_message="x", context="ctx")
        assert reply == "ok"
    finally:
        aio.sleep = orig_sleep

    after = registry.snapshot()
    # 精确增量：1 个逻辑请求、3 次 attempt、2 次 retry（不依赖同进程其他测试累积）
    assert after.get("ai_requests_total", 0) - before.get("ai_requests_total", 0) == 1
    assert after.get("ai_attempts_total", 0) - before.get("ai_attempts_total", 0) == 3
    assert after.get("ai_retry_total", 0) - before.get("ai_retry_total", 0) == 2


async def test_circuit_rejection_metric_labeled_by_level():
    """熔断拒绝按 level 标记（provider/group），不按群标记。"""
    from tests.test_router_regression import make_config as mkcfg

    router, config, ai, sender, mm = build_router(mkcfg(
        AI_MAX_RETRIES=0, AI_CIRCUIT_BREAKER_FAILURES=1, AI_CIRCUIT_BREAKER_PAUSE_SECONDS=60))

    class FailAI:
        async def chat_once(self, **kwargs):
            self._retryable = True
            self._api_backoff = 1.0
            return None, None

    router.ai_client = FailAI()
    before = registry.snapshot()
    await router.guarded_chat(100, 200, user_message="x", context="ctx")  # 失败 → provider OPEN
    await router.guarded_chat(101, 201, user_message="x", context="ctx")  # 被拒
    after = registry.snapshot()
    assert after.get("ai_circuit_rejections_total", 0) - before.get("ai_circuit_rejections_total", 0) == 1

    text = registry.export_text()
    assert 'ai_circuit_rejections_total{level="provider"}' in text
    # 不允许出现按群标记的 label
    assert "group_id" not in text
