"""Reply dispatch: single / fragmented replies with overflow buffering.

Splitting rules (only these, see reply_parser.parse_reply_content):
- total > SPLIT_REPLY_DISABLE_AT (100): whole reply, no fragments
- total < SPLIT_REPLY_LOWER (40): fragment by spaces and punctuation
- otherwise: whole reply

Anti-flood: at most SPLIT_REPLY_MAX_MESSAGES (3) fragments per burst.
Overflow fragments are buffered and sent after a 4-6s delay each.
"""
import asyncio
import inspect
import os
import random
import time
from typing import Optional

from src.core import name_mention as _name_mention
from src.core.conversation import closed_turn, follow_up
from src.core.reply_guard import mention_gate_allows
from src.core.reply_plan import first_text, plan_from_config
from src.core.reply_sender import MultiReplyError, send_plan
from src.core.reply_splitter import SplitSegments
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

_OVERFLOW_MIN_DELAY = 4.0
_OVERFLOW_MAX_DELAY = 6.0


class ReplyDispatchMixin:
    """Hosts must provide sender / config / policy_engine."""

    async def _deliver_image(self, group_id, text, path):
        sm = self.sticker_manager
        deliver = getattr(sm, "deliver", None)
        if inspect.iscoroutinefunction(deliver):
            return await deliver(self.sender, group_id, text, path)
        # 旧版表情包管理器自行处理冷却。
        sm.mark_sent(group_id)
        return await self.sender.send_group_message_with_image(group_id, text, path)

    async def _dispatch_group_reply(self, reply, group_id: int, *, summoned: bool,
                                    request_text: str = "") -> bool:
        """Dispatch an accepted group reply, including duplicate and sticker handling."""
        # 多段回答常有相同的开头，按整轮判重，避免吞掉后续更正。
        content = "\n".join(str(part) for part in reply) if isinstance(reply, (list, tuple)) else first_text(reply)
        if self.policy_engine.is_duplicate_reply(group_id, content):
            logger.debug("Duplicate reply, skip")
            return False

        # 表情包：解析模型回复中的 [STICKER:filename] 标记并发送（多条时标记随首条）
        sticker_path = None
        if self.sticker_manager and self.sticker_manager.is_enabled():
            sticker_path = self.sticker_manager.extract_sticker(first_text(reply))
            if sticker_path:
                if isinstance(reply, SplitSegments):
                    stripped = SplitSegments(
                        [self.sticker_manager.strip_sticker_marker(m) for m in reply])
                    stripped.stickers = list(getattr(reply, "stickers", None) or [])
                    reply = stripped
                elif isinstance(reply, (list, tuple)):
                    reply = [self.sticker_manager.strip_sticker_marker(m) for m in reply]
                else:
                    reply = self.sticker_manager.strip_sticker_marker(reply)
        if sticker_path:
            if not self.sticker_manager.can_send(group_id):
                logger.debug("Sticker cooldown, skip image (text only)")
                sticker_path = None
            else:
                parts = ([str(m) for m in reply if str(m).strip()]
                         if isinstance(reply, (list, tuple)) else
                         ([str(reply)] if str(reply or "").strip() else []))
                reply_text = parts[0] if parts else ""
                success = await self._deliver_image(group_id, reply_text or None, sticker_path)
                if success:
                    self.policy_engine.record_bot_reply(group_id)
                    self.policy_engine.add_context(group_id, 0, reply_text or "[表情包]", is_bot=True)
                    self.policy_engine.add_recent_reply(group_id, reply_text or "[表情包]")
                    logger.info("Sticker sent: %s", sticker_path, extra={"event": "sticker_selected"})
                    self._record_sticker_sent(sticker_path)
                    if len(parts) > 1:
                        rest = SplitSegments(parts[1:]) if isinstance(reply, SplitSegments) else parts[1:]
                        rest_ok = await self._send_reply(rest, group_id=group_id)
                        return bool(rest_ok)
                    return True
                # 图片发送失败：降级发送文本（不静默吞掉正文）
                logger.warning("Sticker send failed, fallback to text: %s", sticker_path)
                return await self._send_reply(reply, group_id=group_id)

        success = await self._send_reply(reply, group_id=group_id)
        if success:
            logger.info("reply_sent g=%s len=%d", group_id, len(first_text(reply)),
                        extra={"event": "reply_sent"})
            if not getattr(reply, "stickers", None):
                options = {"request_text": request_text} if request_text else {}
                await self._maybe_attach_random_sticker(group_id, summoned=summoned, **options)
        else:
            logger.error("Reply send failed")
        return success

    async def _send_reply(self, reply, *, group_id: Optional[int] = None,
                         user_id: Optional[int] = None,
                         record_key: Optional[int] = None) -> bool:
        """Send a reply: string (single) or SplitSegments (fragments)."""
        # 结构化表情包指令（解析层剥离出的控制标记，不依赖文本正则）
        sticker_names = list(getattr(reply, "stickers", None) or [])
        plan = plan_from_config(reply, self.config)
        if not plan:
            # 只有表情包、没有文本：直接发图
            if sticker_names and group_id:
                return await self._send_sticker_files(group_id, sticker_names)
            return False
        # 溢出缓存：plan 已被 clamped 到 3 句，多余片段原样保留在 reply 里
        overflow = []
        if isinstance(reply, SplitSegments) and len(plan.messages) < len(reply):
            overflow = [m for m in list(reply)[len(plan.messages):] if m]

        target = record_key if record_key is not None else (group_id if group_id else user_id)

        async def send_one(msg, _idx):
            if group_id:
                return await self.sender.send_group_message(group_id, msg)
            return await self.sender.send_private_message(user_id, msg)

        delivered = []

        def record_history(text):
            try:
                self.policy_engine.add_context(target, 0, text, is_bot=True)
                self.policy_engine.add_recent_reply(target, text)
            except Exception:
                logger.debug("record reply failed for %s", target)

        def after_sent(idx, _res):
            text = plan.messages[idx]
            if idx == 0 or not plan.count_as_one:
                try:
                    self.policy_engine.record_bot_reply(target)
                except Exception:
                    logger.debug("record reply count failed for %s", target)
            if plan.count_as_one:
                delivered.append(text)
            else:
                record_history(text)

        try:
            results = await send_plan(plan, send_one, on_sent=after_sent)
        except MultiReplyError as exc:
            logger.warning("multi_reply_partial sent=%d failed_at=%d", len(exc.sent), exc.failed_index)
            return False
        finally:
            if delivered:
                record_history("\n".join(delivered)[:200])
        ok = all(bool(r) for r in results) if results else False
        if overflow and ok:
            kwargs = {"group_id": group_id} if group_id else {"user_id": user_id}
            if record_key is not None:
                kwargs["record_key"] = record_key
            self._schedule_overflow(overflow, **kwargs)
            logger.info("fragment_overflow count=%d", len(overflow))
        # 表情包：文本发完后再单独发一条纯图（框架内部指令 → 独立消息）
        if ok and sticker_names and group_id:
            await self._send_sticker_files(group_id, sticker_names)
        return ok

    async def _maybe_attach_random_sticker(self, group_id: int, *, summoned: bool, request_text: str = "") -> None:
        """被召唤回复后按概率附一张随机表情包（受群级冷却约束）。"""
        if not summoned:
            return
        sm = getattr(self, "sticker_manager", None)
        if sm is None or not sm.is_enabled():
            return
        prob = float(getattr(self.config, "STICKER_REPLY_PROBABILITY", 0.0) or 0.0)
        if prob <= 0 or random.random() >= prob or not sm.can_send(group_id):
            return
        recommend = getattr(sm, "recommend", None)
        if callable(recommend) and request_text:
            stickers = recommend(group_id, request_text, limit=1, automatic=True)
            if not stickers:
                return
            pick = stickers[0]
        else:
            stickers = sm.repository.list_ok(limit=200)
            if not stickers:
                return
            pick = random.choice(stickers)
        path = sm.extract_sticker("[STICKER:%s]" % pick["filename"])
        if not path:
            return
        if await self._deliver_image(group_id, None, path):
            self._record_sticker_sent(path)
            logger.info("sticker_attached group=%s file=%s", group_id, pick["filename"],
                        extra={"event": "sticker_attached"})

    async def _send_sticker_files(self, group_id: int, names: list) -> bool:
        """只发表情包（无正文）：解析层产出「仅图」回复时走这里。"""
        _sm = getattr(self, "sticker_manager", None)
        if _sm is None or not _sm.is_enabled() or not names:
            return False
        ok_any = False
        for name in names[:1]:
            if not _sm.can_send(group_id):
                logger.debug("sticker cooldown, skip %s", name)
                break
            path = _sm.extract_sticker("[STICKER:%s]" % name)
            if not path:
                logger.warning("sticker not found: %s", name)
                continue
            if await self._deliver_image(group_id, None, path):
                ok_any = True
                self._record_sticker_sent(path)
                try:
                    self.policy_engine.record_bot_reply(group_id)
                    self.policy_engine.add_context(group_id, 0, "[表情包]", is_bot=True)
                    self.policy_engine.add_recent_reply(group_id, "[表情包]")
                except Exception:
                    logger.debug("record sticker reply failed")
                logger.info("sticker_sent_only group=%s file=%s", group_id, name,
                            extra={"event": "sticker_sent_only"})
        return ok_any

    def _schedule_overflow(self, messages, *, group_id=None, user_id=None,
                           record_key=None) -> None:
        """把溢出分段发送纳入任务管理并按会话串行，避免关闭丢任务/多轮交错乱序。"""
        chains = getattr(self, "_overflow_chains", None)
        if chains is None:
            chains = {}
            self._overflow_chains = chains
        seq_map = getattr(self, "_overflow_seq", None)
        if seq_map is None:
            seq_map = {}
            self._overflow_seq = seq_map
        target_key = str(record_key if record_key is not None
                         else (group_id if group_id else user_id))
        prev = chains.get(target_key)
        seq_map[target_key] = seq_map.get(target_key, 0) + 1
        name = f"overflow:{target_key}:{seq_map[target_key]}"

        messages = list(messages)
        pending_total = getattr(self, "_overflow_remaining", 0) + len(messages)
        self._overflow_remaining = pending_total
        meta = getattr(self, "_overflow_meta", None)
        if meta is None:
            meta = {}
            self._overflow_meta = meta

        async def _runner():
            if prev is not None and not prev.done():
                try:
                    await asyncio.shield(prev)
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                except Exception:  # noqa: BLE001 - 前序失败不阻断本段
                    pass
            await self._send_overflow(messages, group_id=group_id, user_id=user_id,
                                      record_key=record_key)

        manager = getattr(self, "task_manager", None)
        try:
            task = manager.register(name, _runner()) if manager is not None else None
        except RuntimeError:
            task = None
        if task is None:
            task = asyncio.create_task(_runner())
        chains[target_key] = task
        meta[task] = {"target": target_key, "messages": list(messages)}

        def _cleanup(_t):
            meta.pop(_t, None)
            if chains.get(target_key) is _t:
                chains.pop(target_key, None)

        task.add_done_callback(_cleanup)

    async def _drain_overflow(self, timeout: float = 15.0) -> None:
        """停机前等待溢出分段发完：进入快速路径并动态放宽等待上限。"""
        self._overflow_draining = True
        chains = getattr(self, "_overflow_chains", None) or {}
        tasks = [t for t in chains.values() if not t.done()]
        if not tasks:
            return
        remaining = max(0, int(getattr(self, "_overflow_remaining", 0) or 0))
        requested = float(timeout or 0.0)
        # 显式传入的极短超时（测试/强约束场景）按原值生效；默认停机等待按分段数动态放宽上限
        effective = requested if 0.0 < requested < 1.0 else max(
            requested, min(remaining * _OVERFLOW_MAX_DELAY + 5.0, 120.0))
        try:
            _done, pending = await asyncio.wait(tasks, timeout=effective)
        except Exception:  # noqa: BLE001
            pending = set(tasks)
        if pending:
            meta = getattr(self, "_overflow_meta", None) or {}
            lost = []
            for task in pending:
                info = meta.get(task)
                if info:
                    lost.append({"target": info.get("target"), "messages": list(info.get("messages") or [])})
            undelivered = getattr(self, "_overflow_undelivered", None)
            if undelivered is None:
                undelivered = []
                self._overflow_undelivered = undelivered
            undelivered.extend(lost)
            del undelivered[:-100]
            logger.error("overflow_drain_timeout pending=%d remaining=%d timeout=%.1fs lost=%s",
                         len(pending), remaining, effective,
                         [(x.get("target"), len(x.get("messages") or [])) for x in lost])

    async def _send_overflow(self, messages, *, group_id=None, user_id=None,
                             record_key=None) -> None:
        """Send buffered overflow fragments with a 4-6s delay before each."""
        target = record_key if record_key is not None else (group_id if group_id else user_id)
        draining = bool(getattr(self, "_overflow_draining", False))
        for msg in messages:
            if draining:
                await asyncio.sleep(0)
            else:
                await asyncio.sleep(random.uniform(_OVERFLOW_MIN_DELAY, _OVERFLOW_MAX_DELAY))
            try:
                _sm = getattr(self, "sticker_manager", None)
                sticker_record = None
                if _sm is not None and _sm.is_enabled() and "[STICKER:" in str(msg):
                    _path = _sm.extract_sticker(str(msg))
                    if _path and _sm.can_send(group_id or 0):
                        _txt = _sm.strip_sticker_marker(str(msg))
                        msg = (_txt or None, _path)  # 图片发送元组
                        sticker_record = _path
                if isinstance(msg, tuple):
                    ok = await self._deliver_image(group_id, msg[0], msg[1]) if group_id else False
                    msg = msg[0] or "[表情包]"
                elif group_id:
                    ok = await self.sender.send_group_message(group_id, msg)
                else:
                    ok = await self.sender.send_private_message(user_id, msg)
                if ok:
                    if sticker_record:
                        self._record_sticker_sent(sticker_record)
                    self.policy_engine.record_bot_reply(target)
                    self.policy_engine.add_context(target, 0, msg, is_bot=True)
                    self.policy_engine.add_recent_reply(target, msg)
            except Exception:
                logger.warning("overflow send failed: %s", str(msg)[:60])
            self._overflow_remaining = max(0, int(getattr(self, "_overflow_remaining", 0) or 0) - 1)

    def _insight_scope(self) -> str:
        """账号作用域键（与 InsightRecorder/WebUI 的 平台:外部身份 口径一致）。"""
        from src.business.insight_recorder import scope_of
        return scope_of(self.config)

    def _record_sticker_sent(self, sticker_path) -> None:
        insight = getattr(self, "insight", None)
        if insight is None:
            return
        try:
            name = os.path.basename(str(sticker_path)) or "sticker"
            insight.on_sticker_sent(self._insight_scope(), name)
        except Exception:  # noqa: BLE001 - 统计失败不影响发送结果
            logger.debug("sticker_insight_record_failed", exc_info=True)

    def _reply_gate(self, msg, *, named=None) -> tuple[bool, str]:
        """返回 (是否进入回复流程, 稳定原因码)；_should_reply 保持布尔兼容。"""
        if self.config.ONLY_REPLY_WHEN_AT:
            if msg.is_mentioned or msg.is_reply_to_bot:
                return True, "summoned"
            return False, "policy_skipped"
        # 直接回复花璃消息 / 喊花璃名字 = 明确点名，必回
        if msg.is_reply_to_bot:
            return True, "summoned"
        if named is None:
            named = _name_mention.detect(msg, self.config, getattr(self, "group_nicknames", None))
        if named:
            return True, "summoned"
        if msg.is_mentioned:
            # @ 门：默认真实 @ 必回；桥接部署可开 MENTION_REPLY_GATE_ENABLED 限频
            if mention_gate_allows(self.config):
                return True, "summoned"
            return False, "mention_gate"
        if msg.has_at_others or msg.has_reply_to_other or closed_turn(msg.clean_text):
            return False, "not_addressed"
        state = getattr(self.policy_engine, "groups", {}).get(msg.group_id)
        if (state is not None and getattr(self.config, "PROACTIVE_MESSAGE_MAX_PROBABILITY", 0.05) > 0
                and follow_up(state, msg.user_id, msg.full_text or msg.clean_text, time.time())):
            return True, "engaged"
        if self.policy_engine.should_reply_by_context(msg.group_id):
            return True, "engaged"
        return False, "low_signal"

    def _should_reply(self, msg, *, named=None) -> bool:
        ok, reason = self._reply_gate(msg, named=named)
        self._last_reply_reason = reason
        return ok
