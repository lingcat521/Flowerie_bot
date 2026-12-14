"""Personal memory federation. Links point at sources, so unlinking and deletions apply to live reads."""

import asyncio
import re
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, replace

from src.core.conversation import allow_memory
from src.core.memory_parser import MemoryParser
from src.core.sanitizer import validate_memory_content
from src.services.memory_manager import MemoryManager
from src.utils.logging_setup import get_logger

from .agenda import split
from .privacy import Fact, View, current_view, sensitive, topic
from .shared_commands import PAIR
from .store import Room, fingerprint

logger = get_logger(__name__)


@dataclass(frozen=True)
class Owner:
    lane: str
    platform: str
    account: str
    actor: str

    @property
    def key(self):
        return fingerprint(self.lane, self.platform, self.account, self.actor)


def slot_for(text):
    # Topics group memories. Only a named field or the same preference subject can supersede a fact.
    field = re.match(r"^([\w.·-]{1,30})\s*[=：:]\s*\S", text)
    if field:
        return "field:" + field[1].casefold()
    if re.match(r"^(?:我|本人)?(?:现在|最近|以后)?(?:叫我|昵称是|名字是|我叫)", text):
        return "field:昵称"
    subject = MemoryManager._preference_subject(text)
    return "preference:" + subject[0] if subject else "literal:" + fingerprint(text)


class Identities:
    """Two short-lived private challenges. No secrets in the database or inbox."""

    def __init__(self, store):
        self.store = store
        self.pending = OrderedDict()

    def members(self, owner):
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT lane,platform,account,actor FROM flowerie_members
                       WHERE person=(SELECT person FROM flowerie_members WHERE id=?)""",
                (owner.key,),
            ).fetchall()
        return [Owner(*row) for row in rows] or [owner]

    def link(self, first, second):
        if first == second:
            raise ValueError("请使用另一个平台或账号。")
        with self.store.transaction() as sql:
            if self.store.pg:
                sql("LOCK TABLE flowerie_members IN SHARE ROW EXCLUSIVE MODE")
            groups = sql("SELECT id,person FROM flowerie_members WHERE id IN (?,?)", (first.key, second.key)).fetchall()
            if len(groups) == 2:
                raise ValueError("已有绑定，请先核对或解除旧绑定。")
            person = groups[0][1] if groups else uuid.uuid4().hex
            if sql("SELECT count(*) FROM flowerie_members WHERE person=?", (person,)).fetchone()[0] >= 8:
                raise ValueError("每人最多可关联 8 个身份。")
            for owner in (first, second):
                sql(
                    """INSERT INTO flowerie_members(id,person,lane,platform,account,actor)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                    (owner.key, person, owner.lane, owner.platform, owner.account, owner.actor),
                )

    def unlink(self, owner):
        with self.store.transaction() as sql:
            if self.store.pg:
                sql("LOCK TABLE flowerie_members IN SHARE ROW EXCLUSIVE MODE")
            sql("DELETE FROM flowerie_members WHERE id=?", (owner.key,))
            sql("""DELETE FROM flowerie_members WHERE person IN
                   (SELECT person FROM flowerie_members GROUP BY person HAVING count(*)=1)""")

    def revoke(self, owner):
        for key, (_, a, b) in list(self.pending.items()):
            if owner in (a, b):
                self.pending.pop(key)

    def issue(self, first, second, now):
        if len(self.pending) >= 1024:
            self.pending.popitem(last=False)
        code = secrets.token_urlsafe(15)
        self.pending[fingerprint(code)] = now + 300, first, second
        return code

    async def pair(self, owner, op, arg, now):
        if op == "/解绑":
            self.revoke(owner)
            await asyncio.to_thread(self.unlink, owner)
            return "本账号已解除关联，原始记录仍归各自账号。"
        if op == "/绑定状态":
            members = await asyncio.to_thread(self.members, owner)
            return "已关联平台 " + "、".join(x.platform for x in members) if len(members) > 1 else "未绑定"
        if op == "/配对" and not arg:
            self.revoke(owner)
            return (
                "仅在自己的另一账号私聊发送，五分钟有效。绑定后记忆可跨平台使用，高隐私仅限本人私聊。\n/绑定 "
                + self.issue(owner, None, now)
            )
        key = fingerprint(arg)
        pending = self.pending.get(key)
        if not pending or now >= pending[0]:
            raise ValueError("配对码无效或已过期。")
        _, first, second = pending
        if op == "/绑定" and second is None and owner != first:
            self.revoke(owner)
            self.pending.pop(key)
            return (
                f"将与 {first.platform} 共享记忆（高隐私仅限本人私聊）。回到原私聊发送，五分钟有效。\n/确认绑定 "
                + self.issue(first, owner, now)
            )
        if op == "/确认绑定" and first == owner and second is not None:
            self.revoke(first)
            self.revoke(second)
            await asyncio.to_thread(self.link, first, second)
            return f"已绑定 {first.platform} 与 {second.platform}。可用 /解绑 解除。"
        raise ValueError("请在指定的另一个私聊完成配对。")


class SharedMemory:
    def __init__(self, store, legacy, config, clock=time.time):
        self.store, self.legacy, self.config, self.clock = store, legacy, config, clock
        self.identities = Identities(store)

    def enabled(self, room):
        key = room.session
        if key.conversation_type not in ("group", "private"):
            return False
        if key.conversation_type == "private":
            return allow_memory(self.config, -1)
        if key.external_id.isdecimal():
            return allow_memory(self.config, int(key.external_id))
        return allow_memory(self.config, None) and key.external_id not in (
            getattr(self.config, "MEMORY_DISABLED_GROUPS", None) or ()
        )

    def read(self, owner, room):
        if not self.enabled(room):
            return None
        rows = []
        for peer in self.identities.members(owner):
            if peer.lane == "default" and peer.account == str(self.config.BOT_QQ):
                reader = getattr(getattr(self.legacy, "repository", None), "personal_rows", None)
                if reader and self.legacy.enabled:
                    uid = int(peer.actor)
                    for gid, body, stamp, source, status, _attribute, _note_id in reader(uid):
                        if not body or not gid or (gid < 0 and gid != -uid):
                            continue
                        if source and source < 0 and source != -uid:
                            continue
                        if not allow_memory(self.config, gid) or (source and not allow_memory(self.config, source)):
                            continue
                        origin = "private" if gid < 0 or (source and source < 0) else "group"
                        legacy_ref = (
                            "legacy:%s:%s" % (uid, _note_id) if _note_id
                            else "legacy:%s:%s" % (uid, fingerprint(str(gid), str(body))[:16])
                        )
                        rows.append(
                            Fact(
                                "QQ",
                                origin,
                                str(body)[:500],
                                float(stamp or 0),
                                sensitive(body),
                                legacy_ref,
                                status,
                                slot_for(str(body)),
                            )
                        )
            with self.store.transaction(write=False) as sql:
                records = sql(
                    """SELECT uid,source,slot,body,protected,written,status FROM flowerie_facts
                              WHERE owner=? ORDER BY written DESC LIMIT 600""",
                    (peer.key,),
                ).fetchall()
            for ref, source, slot, body, protected, written, state in records:
                src = Room.parse(source)
                if self.enabled(src):
                    rows.append(
                        Fact(
                            peer.platform,
                            src.session.conversation_type,
                            body,
                            written,
                            bool(protected),
                            ref,
                            state,
                            slot,
                        )
                    )
        # Project a single current fact across linked sources without mutating another account's data.
        seen = set()
        protected_slots = {row.slot for row in rows if row.restricted}
        timeline = []
        summaries = {}
        for row in sorted(rows, key=lambda r: r.at, reverse=True):
            status = "expired" if row.slot in seen else row.status
            if status == "current":
                seen.add(row.slot)
            # Use one topic across every revision of a field, even if the new value uses different words.
            if row.slot not in summaries:
                label = topic(row.slot[6:]) if row.slot.startswith("field:") else "个人近况"
                summaries[row.slot] = topic(row.text) if label == "个人近况" else label
            timeline.append(
                replace(row, status=status, protected=row.slot in protected_slots, summary=summaries[row.slot])
            )
        return timeline

    def save(self, owner, room, content, protected=False, event=None, source="user"):
        text = validate_memory_content(content)
        if not self.enabled(room) or not text:
            raise ValueError("记忆已关闭或内容不符合记忆规则。")
        slot = slot_for(text)
        key = owner.key
        operation = fingerprint(key, room.key(), event) if event is not None else None
        with self.store.transaction() as sql:
            if self.store.pg:
                sql("SELECT pg_advisory_xact_lock(hashtext(?))", (key,))
            if operation:
                prior = sql("SELECT uid,protected FROM flowerie_facts WHERE event=?", (operation,)).fetchone()
                if prior:
                    return prior
            prior = sql(
                """SELECT uid,body,protected,written,source FROM flowerie_facts
                        WHERE owner=? AND slot=? AND status='current'""",
                (key, slot),
            ).fetchone()
            private = int(protected or sensitive(text) or bool(prior and prior[2]))
            if prior and prior[1] == text and prior[2] == private and prior[4] == room.key():
                return prior[0], private
            stamp = float(self.clock())
            if prior and prior[1] == text:
                # 同值但隐私级别/来源变化：不新增版本，只更新现有行。
                if private != prior[2] or prior[4] != room.key():
                    sql("UPDATE flowerie_facts SET protected=?,source=? WHERE uid=?",
                        (private, room.key(), prior[0]))
                return prior[0], private
            if prior:
                stamp = max(stamp, prior[3] + 0.000001)
                try:
                    src_row = sql("SELECT source FROM flowerie_fact_sources WHERE uid=?",
                                  (prior[0],)).fetchone()
                    existing_source = str(src_row[0]) if src_row else "legacy"
                except Exception:  # noqa: BLE001 - 旧库缺少来源表时按 legacy 处理
                    existing_source = "legacy"
                from src.business.memory_decay import arbitrate

                decision = arbitrate(
                    existing_value=str(prior[1]), existing_source=existing_source,
                    existing_at=float(prior[3]), incoming_value=text,
                    incoming_source=str(source or "user"), now=stamp,
                )
                if not decision.replaces:
                    return prior[0], int(prior[2])
            uid = uuid.uuid4().hex[:16]
            sql(
                """UPDATE flowerie_facts SET status='expired',replaced_by=?
                WHERE owner=? AND slot=? AND status='current'""",
                (uid, key, slot),
            )
            sql(
                """INSERT INTO flowerie_facts(uid,owner,source,slot,body,protected,written,status,event)
                VALUES(?,?,?,?,?,?,?,'current',?)""",
                (uid, key, room.key(), slot, text, private, stamp, operation),
            )
            try:
                sql("INSERT INTO flowerie_fact_sources(uid,source) VALUES(?,?) "
                    "ON CONFLICT(uid) DO UPDATE SET source=excluded.source",
                    (uid, str(source or "user")))
            except Exception:  # noqa: BLE001 - 来源表可选，失败不影响记忆写入
                pass
            return uid, private

    def remove(self, owner, uid):
        with self.store.transaction() as sql:
            return sql("DELETE FROM flowerie_facts WHERE uid=? AND owner=?", (uid, owner.key)).rowcount

    def clear_source(self, room, owner=None, keyword=None):
        """Legacy forget commands apply to both stores, but only in their own session."""
        where = "source=?"
        params = [room.key()]
        if owner is not None:
            where += " AND owner=?"
            params.append(owner.key)
        if keyword:
            where += " AND " + ("strpos(body,?)>0" if self.store.pg else "instr(body,?)>0")
            params.append(keyword)
        with self.store.transaction() as sql:
            return sql("DELETE FROM flowerie_facts WHERE " + where, params).rowcount

    async def command(self, owner, room, text, event=None):
        op, arg = split(text)
        private = room.session.conversation_type == "private"
        if op in PAIR:
            if not private:
                return "请通过好友私聊操作。"
            return await self.identities.pair(owner, op, arg, int(self.clock()))
        if op == "/删除记忆":
            if private and await asyncio.to_thread(self.remove, owner, arg):
                return "已删除该条记忆。"
            return "请在来源账号确认编号。"
        if not self.enabled(room):
            return "当前会话已关闭记忆。"
        if op == "/记忆目录":
            if not private:
                return "请在私聊查询个人目录。"
            page = int(arg) if arg.isascii() and arg.isdigit() and len(arg) <= 4 else 1
            records = await asyncio.to_thread(self.read, owner, room)
            start = max(0, page - 1) * 12
            return (
                "\n".join(
                    f"{f.ref or '旧库'} {f.platform} {'私聊记忆' if f.origin == 'private' else '群聊记忆'} "
                    + ("受保护" if f.restricted else f.summary)
                    + (" 当前 " if f.status == "current" else " 过时 ")
                    + f.timestamp
                    for f in sorted(records or [], key=lambda f: -f.at)[start : start + 12]
                )
                or "暂无记忆。"
            )
        if op == "/私密记忆" and not private:
            return "请在好友私聊操作。"
        uid, protected = await asyncio.to_thread(self.save, owner, room, arg, op == "/私密记忆", event)
        return f"已记下 {uid}" + ("（高隐私，仅本人私聊可用）" if protected else "")

    async def run(self, owner, room, query, generate, trusted=True, authorize=None):
        def permitted():
            return (
                trusted
                and (authorize is None or authorize())
                and self.enabled(room)
                and getattr(self.config, "AI_MEMORY_ENABLED", True)
                and (room.session.conversation_type != "private" or room.session.external_id == owner.actor)
                and room.session.account_id == owner.account
                and owner.lane == room.lane
            )

        async def refresh():
            if not permitted():
                return None
            rows = await asyncio.to_thread(self.read, owner, room)
            return rows if permitted() else None

        try:
            facts = await refresh()
        except Exception as exc:
            logger.warning("memory_index_unavailable error=%s", type(exc).__name__)
            facts = []
        cap = min(3, max(0, int(getattr(self.config, "MCP_MAX_TOOL_CALLS", 5))))
        def _touch(rows):
            """把"模型真的展开过"记为一次访问；与 owner 作用域同键。"""
            from src.business.memory_decay import touch

            for row in rows:
                ref = getattr(row, "ref", "")
                if ref:
                    touch(self.store, owner.key, ref)

        view = View(facts or [], query, room.session.conversation_type != "private" or not trusted,
                    refresh, cap, on_open=_touch)
        token = current_view.set(view)
        try:
            response = await generate()
            reply, update = view.filter(*response[:2])
            if view.opened:
                try:
                    fresh = await refresh()
                    if fresh is None or any(fact not in fresh for fact in view.disclosed):
                        return ("记忆权限或内容有变动，请重新询问。", None, *response[2:])
                except Exception:
                    return ("暂时无法核对记忆。", None, *response[2:])
            if trusted and owner.lane == "multi" and update and self.enabled(room):
                _, body = MemoryParser().parse_memory_update(update, owner.actor)
                if validate_memory_content(body) and not sensitive(body):
                    try:
                        await asyncio.to_thread(self.save, owner, room, body, False, None, "model")
                    except Exception as exc:
                        logger.warning("personal_note_failed error=%s", type(exc).__name__)
            return (reply, update, *response[2:])
        finally:
            view.closed = True
            current_view.reset(token)
