"""Compose business commands, storage and platform delivery without binding to a Web UI."""

import asyncio
import time
import uuid
from collections import deque

from src.business.agenda import Agenda, Request, command
from src.business.delivery import Reminders
from src.business.documents import Documents
from src.business.editorial import Editorial
from src.business.shared import Owner, SharedMemory
from src.business.shared_commands import MEMORY
from src.business.store import Room, fingerprint
from src.core.private_chat import is_allowed
from src.identity.session import SessionKey
from src.services.reply_policy import auto_reply_decision, runtime_can_send
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)
_DOCUMENT_OPS = {"/资料", "/收录", "/删资料", "/检索", "/对比"}
_ADMIN_OPS = {"/事件", "/复核", "/结案", "/修订", "/取消", "/决议", "/答复", "/记录"}


def plain(text):
    # Render untrusted document fragments and task titles as text, even on string-only gateways.
    text = text.replace("[CQ:", "［CQ:").replace("\0", "")
    return text if len(text) <= 1200 else text[:1180] + "\n（已截断）"


class Workflows:
    def __init__(self, store, router, policy_store, outbox, runtimes, admin, plugins, clock=time.time):
        self.store, self.router, self.config = store, router, router.config
        self.policy_store, self.outbox, self.runtimes = policy_store, outbox, runtimes
        self.admin, self.plugins, self.clock = admin, plugins, clock
        self.memory = SharedMemory(store, router.memory_manager, self.config, clock)
        self.agenda = Agenda(store, getattr(self.config, "DIGEST_TIMEZONE", "Asia/Shanghai"))
        self.documents = Documents(store)
        self.editorial = Editorial(
            store, Room("social", SessionKey(str(self.config.BOT_QQ), "channel", "qzone")), clock
        )
        self.reminders = Reminders(store, self.config, self.agenda.tz, self.allowed, self.deliver)
        self.diagnostics = deque(maxlen=500)
        self.legacy_active = True
        self.business_repo = None

    def room(self, gid):
        return Room("default", SessionKey(str(self.config.BOT_QQ), "group" if gid > 0 else "private", str(abs(gid))))

    def owner(self, room, actor):
        account = room.session.account_id
        platform = "QQ" if room.lane == "default" else self.runtimes[account].platform_id
        return Owner(room.lane, str(platform), account, str(actor))

    async def legacy_chat(self, gid, uid, options):
        trusted = options.pop("_trusted_contact", True)

        async def generate():
            return await self.router.ai_gateway.guarded_chat(gid, uid, **options)

        room = self.room(gid)
        return await self.memory.run(
            self.owner(room, uid), room, options.get("user_message", ""), generate, trusted, lambda: self.allowed(room)
        )

    async def account_chat(self, scope, text, context, ai):
        from src.business.social import guard
        from src.services.reply_policy import current_session_key

        key = current_session_key.get()
        platform = getattr(scope, "platform_id", "")
        generation = guard(self.business_repo, platform, key)
        if generation is None:
            return None, None
        result = await self._account_chat(scope, text, context, ai)
        if generation != guard(self.business_repo, platform, key):
            return None, None
        return result

    async def _account_chat(self, scope, text, context, ai):
        from src.services.reply_policy import current_actor, current_session_key

        key = current_session_key.get()
        actor, trusted = current_actor.get()

        async def generate():
            return await ai.chat_once(user_message=text, context=context, is_mentioned=True)

        if not key or not actor or scope.account_id != key.account_id:
            return await generate()
        room = Room("multi", key)
        trusted = (
            trusted
            and self.allowed(room)
            and key.conversation_type in ("private", "group")
            and (key.conversation_type != "private" or key.external_id == actor)
        )
        return await self.memory.run(self.owner(room, actor), room, text, generate, trusted, lambda: self.allowed(room))

    async def forget(self, gid, user=None, keyword=None):
        room = self.room(gid)
        owner = self.owner(room, user) if user is not None else None
        return await asyncio.to_thread(self.memory.clear_source, room, owner, keyword)

    def trace(self, room, action, reason):
        self.diagnostics.append(dict(at=int(self.clock()), room=room.key(), action=action, reason=reason))

    def trace_policy(self, key, decision):
        if key.account_id == decision.account_id and key.conversation_type in {"private", "group"}:
            self.trace(Room("multi", key), "reply", decision.reason.value)

    def private_allowed(self, session):
        return (
            session.conversation_type == "private"
            and getattr(self.config, "AI_ENABLED", True)
            and self.allowed(Room("multi", session))
        )

    def allowed(self, room):
        key = room.session
        if key.conversation_type not in ("group", "private"):
            return False
        if room.lane == "default":
            if not self.legacy_active or key.account_id != str(self.config.BOT_QQ):
                return False
            if key.conversation_type == "group":
                return self.router._in_whitelist(int(key.external_id))
            return bool(self.config.PRIVATE_CHAT_ENABLED and is_allowed(self.config, int(key.external_id)))
        rt = self.runtimes.get(key.account_id)
        if room.lane != "multi" or rt is None:
            return False
        from src.business.social import guard

        if guard(self.business_repo, getattr(rt, "platform_id", ""), key) is None:
            return False
        return auto_reply_decision(self.policy_store, key.account_id, key, can_send=runtime_can_send(rt)).allowed

    async def deliver(self, room, text, operation):
        if not self.allowed(room):
            return "failed"
        key = room.session
        if room.lane == "default":
            result = await self.router.sender.send_business_text(
                int(key.external_id), plain(text), private=key.conversation_type == "private"
            )
            status = "accepted" if result else "unknown"
        else:
            result = await self.outbox.send(self.runtimes[key.account_id], key, plain(text), operation_key=operation)
            status = result.operation.status
        self.trace(room, "send", status)
        return status

    def stage(self, user, group, name, text):
        self.documents.stage(self.room(group), str(user), name, text, int(self.clock()))

    async def legacy(self, event, gid):
        if not command(event.text):
            return False
        if gid < 0 and event.scene in ("temp", "stranger"):
            return True
        return await self._handle(self.room(gid), event)

    async def multi(self, runtime, event, key):
        if event.kind != "message" or not command(event.text):
            return False
        if key is None or key.account_id != runtime.account_id or not event.actor_id:
            return True
        return await self._handle(Room("multi", key), event)

    async def _handle(self, room, event):
        op = command(event.text)
        actor = str(event.actor_id)
        source = str(event.message_id) if event.message_id is not None else (event.event_id or None)
        try:
            if not self.allowed(room) or not actor or actor == "0":
                self.trace(room, op, "denied")
                return True
            if event.has_at_others and op != "/举报":
                return True
            moderator = False
            if room.lane == "default" and room.session.conversation_type == "group" and op in _ADMIN_OPS:
                moderator = int(actor) in (getattr(self.config, "ADMIN_QQ_IDS", ()) or ())
                if not moderator and self.admin:
                    moderator = await self.admin.member_role(int(room.session.external_id), int(actor), fresh=True) in (
                        "owner",
                        "admin",
                    )
            req = Request(room, actor, event.text, source, moderator, str(event.reply_id or ""))
            now = int(self.clock())
            try:
                if len(req.text) > 500 or "\0" in req.text:
                    raise ValueError("指令过长或含不可用字符。")
                if op == "/草稿":
                    poster = getattr(self.router, "_qzone_poster", None)
                    if (
                        room.lane != "default"
                        or room.session.conversation_type != "private"
                        or event.scene in ("temp", "stranger")
                        or int(actor) not in (getattr(self.config, "ADMIN_QQ_IDS", ()) or ())
                    ):
                        return True
                    if poster is None or not poster.review:
                        return True
                    result = await self.editorial.moderate(req.text, poster.publish_payload)
                elif op in MEMORY:
                    if event.scene in ("stranger", "temp"):
                        return True
                    if room.session.conversation_type == "private" and room.session.external_id != actor:
                        return True
                    result = await self.memory.command(self.owner(room, actor), room, req.text, source)
                elif op in _DOCUMENT_OPS:
                    if op == "/收录" and room.lane == "default" and room.session.conversation_type == "group":
                        gid, uid = int(room.session.external_id), int(actor)
                        if f"{uid}_{gid}" in self.router.global_state.pending_files:
                            self.documents.recent.pop((room, actor), None)
                            await self.router.assembler._assemble_pending_file(uid, gid)
                    result = await asyncio.to_thread(self.documents.execute, req, now, self.documents.take(req, now))
                    if op == "/删资料":
                        self.documents.recent.pop((room, actor), None)
                elif room.lane == "multi" and op in {"/举报", "/事件", "/复核", "/结案", "/申诉"}:
                    result = "本账号尚未接入群角色验证，事件管理不可用。"
                else:
                    result = await asyncio.to_thread(self.agenda.execute, req, now)
            except ValueError as error:
                result = str(error)
                self.trace(room, op, "invalid")
            else:
                self.trace(room, op, "handled")
            key = fingerprint("command", room.key(), actor, source or uuid.uuid4().hex)
            await self.deliver(room, result, key)
        except Exception as exc:
            # Once recognized, never hand a command back to the LLM on ambiguous send failures.
            self.trace(room, op, "error")
            logger.warning("business_command_failed command=%s error=%s", op, type(exc).__name__)
        return True

    async def flagged(self, event):
        """A detector signal opens a review, never an automatic penalty."""
        room = self.room(event.group_id)
        now = int(self.clock())
        try:
            await asyncio.to_thread(
                self.store.create,
                room,
                "case",
                str(event.actor_id),
                "pending",
                {"category": "引战检测待核实", "evidence": str(event.message_id or "")},
                now,
                source=f"signal:{now // 600}",
                actor="detector",
                cap=20,
                ttl=604800,
            )
        except Exception as exc:
            logger.warning("review_create_failed error=%s", type(exc).__name__)

    async def digest(self, gid, day, now):
        if gid <= 0:
            return
        room = self.room(gid)

        def checkpoint():
            # Keep references only. A revision or withdrawal always wins over yesterday's summary.
            refs = {
                kind: [x.uid for x in self.store.items(room, kind, now) if x.state != "cancelled"]
                for kind in ("question", "decision")
            }
            if not any(refs.values()):
                return None
            return self.store.create(room, "daily", "system", "active", {"date": day, "refs": refs}, now, source=day)

        result = await asyncio.to_thread(checkpoint)
        if result and result[1] and self.plugins:
            record = result[0]
            await asyncio.wait_for(
                self.plugins.dispatch_event(
                    "agenda_digest",
                    {
                        "kind": "agenda_digest",
                        "scope": "group",
                        "group_id": gid,
                        "date": day,
                        "counts": {k: len(v) for k, v in record.data["refs"].items()},
                    },
                ),
                timeout=5,
            )

    async def notice_loop(self):
        from src.business.notifications import tick

        while True:
            try:
                await tick(self, int(self.clock()))
            except Exception as exc:
                logger.warning("project_notice_failed error=%s", type(exc).__name__)
            await asyncio.sleep(15)

    async def loop(self):
        cleanup = 0
        while True:
            now = int(self.clock())
            try:
                self.documents.expire(now)
                if now >= cleanup:
                    await asyncio.to_thread(self.store.purge, now)
                    cleanup = now + 3600
                await self.reminders.tick(now)
            except Exception as exc:
                logger.warning("business_tick_failed error=%s", type(exc).__name__)
            await asyncio.sleep(15)
