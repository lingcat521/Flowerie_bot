"""Captured group delivery contracts for the extracted post-model dispatch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.core.reply_splitter import SplitSegments
from tests.test_router_regression import build_router


@pytest.mark.parametrize("scenario", ["duplicate", "sticker_failure", "sticker_success", "cooldown", "multi"])
async def test_group_delivery_matches_sender_and_state_contract(scenario):
    router, _, _, sender, _ = build_router()
    trace = []
    router.policy_engine.is_duplicate_reply = lambda *_: scenario == "duplicate"
    router.policy_engine.record_bot_reply = lambda *args: trace.append(("count", args))
    router.policy_engine.add_context = lambda *args, **kwargs: trace.append(("context", args, kwargs))
    router.policy_engine.add_recent_reply = lambda *args: trace.append(("recent", args))
    router._maybe_attach_random_sticker = AsyncMock()
    router.sticker_manager = SimpleNamespace(
        is_enabled=lambda: scenario != "multi",
        extract_sticker=lambda _: "cat.png",
        strip_sticker_marker=lambda text: text.replace("[STICKER:cat.png]", ""),
        can_send=lambda _: scenario != "cooldown",
        mark_sent=lambda group: trace.append(("sticker_mark", group)),
    )

    async def image(group, text, path):
        trace.append(("image", group, text, path))
        return scenario == "sticker_success"

    sender.send_group_message_with_image = image
    reply = SplitSegments(["first", "second"]) if scenario == "multi" else "hello[STICKER:cat.png]"
    await router._dispatch_group_reply(reply, 123, summoned=True)
    if scenario == "duplicate":
        assert trace == [] and sender.sent == []
    elif scenario == "sticker_failure":
        assert trace == [("sticker_mark", 123), ("image", 123, "hello", "cat.png")]
        assert sender.sent == []
    elif scenario == "sticker_success":
        assert [item[0] for item in trace] == ["sticker_mark", "image", "count", "context", "recent"]
        assert trace[3][1] == (123, 0, "hello") and trace[3][2] == {"is_bot": True}
        assert trace[4] == ("recent", (123, "hello"))
        assert sender.sent == []
    else:
        texts = ["first", "second"] if scenario == "multi" else ["hello"]
        assert [text for _, text in sender.sent] == texts
        assert [item[0] for item in trace] == ["count", "context", "recent"]
        assert [item[1][-1] for item in trace if item[0] == "recent"] == ["\n".join(texts)]
        router._maybe_attach_random_sticker.assert_awaited_once_with(123, summoned=True)
