"""Bounded document workspace. An upload alone never authorizes durable indexing."""

from collections import OrderedDict
from difflib import unified_diff

from src.core.conversation import terms

from .agenda import split
from .store import fingerprint


class Documents:
    def __init__(self, store):
        self.store = store
        self.recent = OrderedDict()

    def expire(self, now):
        while self.recent and next(iter(self.recent.values()))[0] <= now:
            self.recent.popitem(last=False)

    def stage(self, room, actor, name, text, now):
        self.expire(now)
        key = (room, actor)
        self.recent.pop(key, None)
        if text.strip():
            self.recent[key] = (now + 300, name[:100], text[:32000])
        if len(self.recent) > 64:
            self.recent.popitem(last=False)

    def take(self, req, now):
        self.expire(now)
        return self.recent.get((req.room, req.actor))

    def execute(self, req, now, staged=None):
        op, arg = split(req.text)
        room, user = req.room, req.actor
        if op == "/收录":
            if not staged or staged[0] <= now:
                raise ValueError("请先上传可解析文件，并在五分钟内收录。")
            _, filename, text = staged
            name = arg or filename
            if not 1 <= len(name) <= 100:
                raise ValueError("资料名称上限为 100 字。")
            digest = fingerprint(name, text)
            data = {"name": name, "file": filename, "text": text}
            item, created = self.store.create(
                room, "document", user, "active", data, now, source=digest, cap=20, ttl=7 * 86400
            )
            return (
                "已收录 " if created else "已有相同版本 "
            ) + f"{item.uid} {name} 解析片段 {len(text)} 字，有效 7 天。"
        rows = self.store.items(room, "document", now, owner=user)
        if op == "/资料":
            return "\n".join(f"{row.uid} {row.data['name'][:40]}" for row in rows) or "尚无资料。"
        if op == "/检索":
            if not 1 <= len(arg) <= 80:
                raise ValueError("请输入 1 到 80 字的关键词。")
            hits = []
            tokens = terms(arg)
            for row in rows:
                best = None
                for n, line in enumerate(row.data["text"].splitlines(), 1):
                    exact = line.casefold().find(arg.casefold())
                    score = 1000 if exact >= 0 else len(tokens & terms(line))
                    if score and (not best or score > best[0]):
                        start = max(0, exact - 30)
                        best = score, f"{row.uid} L{n} {line[start : start + 120]}"
                if best:
                    hits.append(best)
            # No network request. Keep private jobs pinned to their owner, current decisions to their room.
            for kind, label in (("decision", "决议"), ("question", "问题"), ("task", "我的事项")):
                for item in self.store.items(room, kind, now, owner=user if kind == "task" else None):
                    if item.state in {"cancelled", "done"}:
                        continue
                    body = item.data["text"] + (" → " + item.data["answer"] if "answer" in item.data else "")
                    score = 1000 if arg.casefold() in body.casefold() else len(tokens & terms(body))
                    if score:
                        hits.append((score, f"{label} {item.uid} v{item.version} {body[:120]}"))
            return "\n".join(hit for _, hit in sorted(hits, reverse=True)[:6]) or "未找到相关片段。"
        lookup = {row.uid: row for row in rows}
        if op == "/删资料" and arg in lookup and self.store.delete(lookup[arg]):
            return "已删除该版本及记录。"
        if op == "/对比":
            a, b = split(arg)
            if a in lookup and b in lookup:
                # Bound pathological diffs, and explicitly disclose partial comparisons.
                old, new = [lookup[key].data["text"].splitlines() for key in (a, b)]
                partial = max(len(old), len(new)) > 600
                diff = unified_diff(old[:600], new[:600], fromfile=a, tofile=b, n=1, lineterm="")
                body = "\n".join(diff) or "范围内未发现文本差异。"
                return ("仅比较前 600 行\n" if partial else "") + body
        raise ValueError("请使用 /资料 查看本会话内自己的有效编号。")
