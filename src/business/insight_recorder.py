"""Single optional sink for the business signals the insight page reads.

Every write goes through here so the hot path never grows a second try/except
and so a broken insight table can never break a reply. Callers pass plain values;
this class owns the stores and swallows its own failures, logging at debug level
(the operator sees a gap in the page, not a broken bot).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from src.business.fan_profile import FanProfiles
from src.business.qq_relations import Relations
from src.business.reply_plan import Plan, Signal, Stage, TraceLog, looks_like_question, plan
from src.business.sticker_feedback import StickerFeedback
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: A sticker is attributed as "answered" only if the reply came within this window.
STICKER_REPLY_WINDOW = 300.0


@dataclass(frozen=True)
class Inbound:
    """What the router knows about one inbound message, in plain types."""

    room: str
    user: str
    text: str
    mentioned: bool = False
    reply_to_bot: bool = False
    has_reply_to_other: bool = False
    has_at_others: bool = False
    now: float = 0.0
    group_id: str = ""
    at_targets: tuple = ()


class InsightRecorder:
    """Owns relations/mood/sticker/decision records behind one guard."""

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        self._on = True
        try:
            self.relations = Relations(store, clock)
            self.stickers = StickerFeedback(store, clock)
            self.traces = TraceLog(store)
            self.fans = FanProfiles(store, clock)
        except Exception as exc:  # noqa: BLE001 - 建表失败时整体停用，不影响宿主
            logger.warning("insight_store_unavailable err=%s: %s", type(exc).__name__, exc)
            self._on = False

    @property
    def enabled(self) -> bool:
        return self._on

    # ---------- 入站 ----------
    def on_inbound(self, item: Inbound) -> None:
        """Record one inbound message: relations, mood, and sticker outcome."""
        if not self._on:
            return
        stamp = float(item.now or self.clock())
        room_key = ("%s|group:%s" % (item.room, item.group_id)) if item.group_id else item.room
        try:
            if item.mentioned or item.reply_to_bot:
                self.relations.record(room_key, item.user, "bot", "reply", 1.0, stamp)
            if item.has_reply_to_other:
                self.relations.record(room_key, item.user, "room", "reply", 0.5, stamp)
            targets = tuple(str(t) for t in (item.at_targets or ()) if str(t))
            if targets:
                for target in targets:
                    self.relations.record(room_key, item.user, target, "mention", 0.5, stamp)
            elif item.has_at_others:
                self.relations.record(room_key, item.user, "room", "mention", 0.5, stamp)
            self.relations.record_mood(room_key, item.user, item.text, stamp)
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_inbound_failed err=%s", type(exc).__name__)
            return
        try:
            last = self.stickers.last_sent(item.room, within=STICKER_REPLY_WINDOW, now=stamp)
            if last:
                self.stickers.record_outcome(item.room, last, "replied", stamp)
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_sticker_outcome_failed err=%s", type(exc).__name__)

    # ---------- 决策 ----------
    def on_decision(self, room: str, signal: Signal, result: Plan, now: float | None = None) -> None:
        """Persist why the bot answered or stayed silent."""
        if not self._on:
            return
        try:
            self.traces.record("r:" + str(room), room, signal, result, now)
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_decision_failed err=%s", type(exc).__name__)

    # ---------- 出站 ----------
    def on_sticker_sent(self, room: str, name: str, now: float | None = None) -> None:
        if not self._on:
            return
        try:
            self.stickers.record_send(room, name, now)
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_sticker_send_failed err=%s", type(exc).__name__)

    def on_sticker_outcome(self, room: str, name: str, outcome: str,
                           now: float | None = None) -> bool:
        if not self._on:
            return False
        try:
            return bool(self.stickers.record_outcome(room, name, outcome, now))
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_sticker_outcome_record_failed err=%s", type(exc).__name__)
            return False

    # ---------- 粉丝 ----------
    def on_fan_event(self, account: str, fan: str, kind: str, text: str,
                     now: float | None = None) -> None:
        if not self._on:
            return
        try:
            self.fans.record(account, fan, kind, text, now)
        except Exception as exc:  # noqa: BLE001
            logger.debug("insight_fan_failed err=%s", type(exc).__name__)


def scope_of(config) -> str:
    """旧单实例路由的作用域：与 WebUI 的「平台:外部身份」口径一致。"""
    return "qq:%s" % (getattr(config, "BOT_QQ", 0),)


def account_scope(platform_id: str, account_id: str, self_identity: dict | None = None) -> str:
    """统一「平台:外部身份」作用域；无身份时退回 平台:账号ID。"""
    ident = self_identity or {}
    user_id = str(ident.get("user_id") or "").strip()
    platform = str(ident.get("platform") or platform_id or "").strip()
    if user_id and platform:
        return "%s:%s" % (platform, user_id)
    return "%s:%s" % (platform_id, account_id)


def note_inbound(recorder, config, msg, raw_time=0.0) -> None:
    """供 MessageRouter 调用的一行接线；recorder 为 None 时直接返回。

    只读消息对象的公共字段，不关心其具体类型，便于测试用轻量替身。
    """
    if recorder is None:
        return
    targets = []
    bot_qq = str(getattr(config, "BOT_QQ", "") or "").strip()
    for segment in getattr(msg, "message_array", None) or []:
        if not isinstance(segment, dict) or segment.get("type") != "at":
            continue
        data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
        target = str(data.get("qq") or data.get("user_id") or "").strip()
        if target and target != "all" and (not bot_qq or target != bot_qq) and target not in targets:
            targets.append(target)
    recorder.on_inbound(Inbound(
        room=scope_of(config),
        user=str(getattr(msg, "user_id", "") or ""),
        text=str(getattr(msg, "full_text", "") or ""),
        mentioned=bool(getattr(msg, "is_mentioned", False)),
        reply_to_bot=bool(getattr(msg, "is_reply_to_bot", False)),
        has_reply_to_other=bool(getattr(msg, "has_reply_to_other", False)),
        has_at_others=bool(getattr(msg, "has_at_others", False)),
        now=float(raw_time or 0) or 0.0,
        group_id=str(getattr(msg, "group_id", "") or ""),
        at_targets=tuple(targets),
    ))


def note_decision(recorder, config, msg, should_reply, *,
                  reason: str | None = None, action: str | None = None,
                  scope: str | None = None) -> None:
    """把策略层结论写成三阶段轨迹；只是记录，不参与是否回复。

    reason/action 由调用方传入真实拦截原因（冷却/预算/发送失败等），避免页面
    把被拦截的消息显示成「回了」。
    """
    if recorder is None:
        return
    try:
        text = str(getattr(msg, "clean_text", "") or "")
        if reason is None:
            reason = getattr(msg, "decision_reason", None)
        summoned = bool(getattr(msg, "is_mentioned", False)) or bool(getattr(msg, "is_reply_to_bot", False))
        signal = Signal(text=text, mentioned=summoned, direct=summoned,
                        is_question=looks_like_question(text), enabled=True)
        result = plan(signal)
        effective_action = action or ("reply" if should_reply else "silent")
        if effective_action in ("reply", "ask"):
            gate_reason = reason or ("summoned" if summoned else "engaged")
            result.stages = [Stage("gate", "reply", gate_reason, 1.0)] + list(result.stages[1:])
            if effective_action == "ask" and result.stages:
                result.stages.append(Stage("direction", "ask", "missing_field", 0.6))
                result.stages.append(Stage("content", "ask", "missing_field", 0.6))
        else:
            result.stages = [Stage("gate", "silent", reason or "policy_skipped", 0.0)]
        recorder.on_decision(scope if scope is not None else scope_of(config), signal, result)
    except Exception as exc:  # noqa: BLE001 - 记录失败不影响回复
        logger.debug("insight_decision_record_failed err=%s", type(exc).__name__)
