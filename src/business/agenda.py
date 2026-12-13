"""Explicit commitments, questions and decisions. Only direct message text is executable."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .shared_commands import MEMORY
from .store import Room

COMMANDS = frozenset(
    (
        "/事项",
        "/待办",
        "/提醒",
        "/改期",
        "/完成",
        "/取消",
        "/记录",
        "/回顾",
        "/决议",
        "/问题",
        "/答复",
        "/修订",
        "/举报",
        "/事件",
        "/复核",
        "/结案",
        "/申诉",
        "/草稿",
        "/收录",
        "/资料",
        "/检索",
        "/删资料",
        "/对比",
    )
)
STATUS = {
    "open": "待办",
    "notified": "已提醒",
    "unknown": "送达待核对",
    "failed": "未送达",
    "missed": "已错过",
    "done": "已完成",
    "cancelled": "已取消",
    "active": "有效",
    "pending": "待处理",
    "review": "复核中",
    "closed": "已结案",
    "answered": "已答复",
}


@dataclass(frozen=True)
class Request:
    room: Room
    actor: str
    text: str
    source: str | None = None
    moderator: bool = False
    reply_id: str = ""


def zone(name):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError, TypeError:
        return ZoneInfo("Asia/Shanghai")


def parse_time(value, now, tz):
    match = re.fullmatch(r"([0-9]{1,5})(分钟|小时|天|m|h|d)后?", value)
    if match:
        units = {"分钟": 60, "小时": 3600, "天": 86400, "m": 60, "h": 3600, "d": 86400}
        due = now + int(match[1]) * units[match[2]]
    else:
        match = re.fullmatch(r"(今天|明天|后天|\d{4}-\d{2}-\d{2}T)(\d{1,2}):(\d{2})", value)
        if not match:
            raise ValueError("时间示例 30分钟后、明天08:30、2027-01-01T12:00")
        try:
            date = (
                datetime.strptime(match[1], "%Y-%m-%dT").date()
                if match[1].endswith("T")
                else datetime.fromtimestamp(now, tz).date() + timedelta(days=["今天", "明天", "后天"].index(match[1]))
            )
            target = datetime(date.year, date.month, date.day, int(match[2]), int(match[3]), tzinfo=tz)
            due = int(target.timestamp())
            if datetime.fromtimestamp(due, tz) != target or target.replace(fold=1).timestamp() != due:
                raise ValueError
        except ValueError as error:
            raise ValueError("日期无效或时区存在歧义，请改用相对时间。") from error
    if not 0 < due - now <= 30 * 86400:
        raise ValueError("请选择未来 30 天内的时间。")
    return due


def split(value):
    pieces = value.strip().split(maxsplit=1)
    return (pieces[0], pieces[1] if len(pieces) > 1 else "") if pieces else ("", "")


def title(value):
    if not 1 <= len(value) <= 200:
        raise ValueError("内容需为 1 到 200 字。")
    return " ".join(value.split())


def command(text):
    if not text or not text.lstrip().startswith("/"):
        return ""
    op = split(text)[0]
    return op if op in COMMANDS or op in MEMORY else ""


def format_item(item, tz):
    date = datetime.fromtimestamp(item.data.get("scheduled", item.due), tz).strftime("%m-%d %H:%M ") if item.due else ""
    return f"{item.uid} {STATUS[item.state]} {date}{item.data['text'][:80]}"


class Agenda:
    def __init__(self, store, timezone):
        self.store = store
        self.tz = zone(timezone)

    def execute(self, req, now, *, expected_version=None):
        op, arg = split(req.text)
        room, actor = req.room, req.actor
        group = room.session.conversation_type == "group"
        if op == "/事项":
            return (
                "/提醒 明天08:30 备份\n/待办 内容 或 /待办\n/完成 编号 · /取消 编号 · /改期 编号 30分钟后\n"
                "/问题 内容 · /答复 编号 内容 · /决议 内容 · /修订 编号 内容\n"
                "/回顾 [日期] · /记录 编号 · /举报 原因\n/记住 字段=值 · /记忆目录 · /私密记忆 字段=值 · /配对\n/收录 · /资料 · /检索 关键词 · /对比 编号 编号 · /删资料 编号"
            )
        if op == "/回顾":
            return self.review(room, actor, now, arg)
        if op == "/待办" and not arg:
            tasks = self.store.items(room, "task", now, owner=actor, limit=200)
            return (
                "\n".join(format_item(x, self.tz) for x in tasks if x.state not in {"cancelled", "done"})
                or "暂无待办。"
            )
        if op == "/事件":
            if not group or not req.moderator:
                raise ValueError("仅本群管理员可查看事件。")
            return (
                "\n".join(
                    f"{x.uid} {STATUS[x.state]} {x.data['category']}"
                    for x in self.store.items(room, "case", now)
                    if x.state != "closed"
                )
                or "暂无待处理事件。"
            )
        if op in ("/待办", "/提醒", "/决议", "/问题", "/举报"):
            kind, state = {
                "/待办": ("task", "open"),
                "/提醒": ("task", "open"),
                "/决议": ("decision", "active"),
                "/问题": ("question", "pending"),
                "/举报": ("case", "pending"),
            }[op]
            if kind == "decision" and group and not req.moderator:
                raise ValueError("群决议仅限管理员确认。")
            if kind == "case" and not group:
                raise ValueError("请在相关群内引用原消息举报。")
            due = 0
            if op == "/提醒":
                clock, arg = split(arg)
                due = parse_time(clock, now, self.tz)
            data = {"text": title(arg)}
            if kind == "case":
                if not req.reply_id:
                    raise ValueError("请引用原消息并输入 /举报 原因。")
                data.update(category="成员举报", evidence=req.reply_id)
            item, created = self.store.create(
                room, kind, actor, state, data, now, due=due, source=req.source, cap=20, ttl=60 * 86400
            )
            if kind == "case":
                return f"事件 {item.uid} 已登记，等待复核。"
            result = format_item(item, self.tz)
            return result + (" " + self.tz.key if item.due else "")
        uid, detail = split(arg)
        item = self.store.get(room, uid, now)
        if not item or item.kind not in {"task", "question", "decision", "case"}:
            raise ValueError("找不到可操作的记录。")
        if expected_version is not None and item.version != expected_version:
            raise ValueError("记录已更新，请刷新后重试。")
        own = actor == item.owner
        public = item.kind in {"decision", "question"}
        if not (own or public or (item.kind == "case" and req.moderator)):
            raise ValueError("找不到可操作的记录。")
        if op == "/记录":
            trail = self.store.history(room, uid)
            body = format_item(item, self.tz) if item.kind != "case" else item.data["category"]
            return (
                body
                + "\n"
                + "\n".join(
                    f"v{v} {datetime.fromtimestamp(t, self.tz):%m-%d %H:%M} {STATUS[s]}" for v, t, _, _, s in trail[-6:]
                )
            )
        data = item.data.copy()
        state, due = item.state, item.due
        if item.kind == "task" and own and state not in ("done", "cancelled"):
            if op == "/改期" and state in ("open", "failed", "missed", "notified"):
                due, state = parse_time(detail, now, self.tz), "open"
                data.pop("scheduled", None)
                data.pop("operation", None)
                if due >= item.expires:
                    raise ValueError("改期超过记录保留期，请新建提醒。")
            elif op in ("/完成", "/取消") and not detail:
                if state == "unknown" and op == "/取消":
                    raise ValueError("发送已经开始，无法撤回。")
                state = "done" if op == "/完成" else "cancelled"
            else:
                raise ValueError("可用 /完成 编号、/取消 编号、/改期 编号 时间。")
        elif (
            item.kind == "decision"
            and op in ("/修订", "/取消")
            and state == "active"
            and (req.moderator if group else own)
        ):
            if op == "/修订":
                data["previous"] = [*data.get("previous", []), data["text"]][-10:]
                data["text"] = title(detail)
            else:
                state = "cancelled"
        elif item.kind == "question" and state == "pending" and (own or req.moderator) and op in ("/答复", "/取消"):
            if op == "/答复":
                data["answer"] = title(detail)
                state = "answered"
            else:
                state = "cancelled"
        elif item.kind == "case" and req.moderator and op == "/复核" and state == "pending":
            state = "review"
        elif item.kind == "case" and req.moderator and op == "/结案" and state == "review":
            state, data["resolution"] = "closed", title(detail)
        elif item.kind == "case" and own and op == "/申诉" and state == "closed" and not data.get("appeal"):
            state, data["appeal"] = "review", title(detail)
        else:
            raise ValueError("权限不足或状态不允许该操作。")
        changed = self.store.change(item, state, actor, op, now, data=data, due=due)
        if not changed:
            raise ValueError("记录已更新，请刷新后重试。")
        return f"{uid} {STATUS[state]}" if item.kind == "case" else format_item(changed, self.tz)

    def review(self, room, actor, now, day=""):
        lines = []
        refs = None
        if day:
            records = self.store.items(room, "daily", now, limit=32)
            refs = next((r.data["refs"] for r in records if r.data["date"] == day), None)
            if refs is None:
                return "没有该日的事项摘要。日期格式为 YYYY-MM-DD。"
            lines.append(day + " 的议题，按最新状态显示")
        for kind, label in (("decision", "决议"), ("question", "问题"), ("task", "你的事项")):
            if refs is None:
                rows = self.store.items(room, kind, now, owner=actor if kind == "task" else None, limit=200)
            else:
                rows = [r for uid in refs.get(kind, []) if (r := self.store.get(room, uid, now))]
            kept = [r for r in rows if r.state not in {"cancelled", "done"}]
            for row in kept[:4]:
                answer = " → " + row.data["answer"][:60] if "answer" in row.data else ""
                lines.append(label + " " + format_item(row, self.tz) + answer)
        return "\n".join(lines) or "暂无有效决议、问题或待办。"
