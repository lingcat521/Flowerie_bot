"""X account supervisor and the sole Web UI command entry."""

import asyncio
from datetime import datetime

from src.business.x_discussion import PROFILES, image_asset, post_id, xid
from src.business.x_journal import XError, require, uid
from src.utils.logging_setup import get_logger

from .x_editor import Editor

logger = get_logger(__name__)


def due_time(value, now):
    if not value:
        return 0
    instant = datetime.fromisoformat(value)
    require(instant.tzinfo and now < instant.timestamp() <= now + 2592000, "schedule")
    return int(instant.timestamp())


class XStudio(Editor):
    async def execute(self, aid, action, form):
        async with self.locks[aid]:
            info = self.identity(aid, active=False)
            require(form.get("generation") == info["generation"], "stale")
            key = form.get("key", "")
            rev = int(form.get("rev") or 0)
            now = self.now()
            if action in {
                "approve",
                "publish",
                "cancel",
                "disconnect",
                "forget",
                "media",
                "reconcile",
                "settings",
                "fact",
                "suggest",
            }:
                require(form.get("confirm") == "yes", "confirm")
            if action == "settings":
                limit = int(form["limit"])
                require(form["profile"] in PROFILES and 0 <= limit <= 100000)
                with self.db.tx(aid) as t:
                    prior = t.check("identity", "main", rev)
                    t.put(
                        "identity",
                        "main",
                        dict(
                            prior,
                            profile=form["profile"],
                            auto=form.get("auto") == "yes",
                            model=form.get("model") == "yes",
                            limit=limit,
                        ),
                    )
            elif action == "disconnect":
                self.offline(aid, disconnect=True)
            elif action == "sync":
                await self.sync(aid)
            elif action == "import":
                await self.lookup(aid, post_id(form["post"]), inbox=True)
            elif action == "expand":
                row = await self.lookup(aid, key)
                visited = {key}
                root = row["root"]
                for _ in range(4):
                    parent = row["parent"]
                    if not parent or parent in visited:
                        break
                    visited.add(parent)
                    row = await self.lookup(aid, parent)
                if root not in visited:
                    await self.lookup(aid, root)
            elif action == "forget":
                with self.db.tx(aid) as t:
                    t.forget(form["kind"], key, rev)
            elif action == "mute":
                with self.db.tx(aid) as t:
                    row = t.check("post", key, rev)
                    require(row.get("inbox"))
                    t.put("post", key, dict(row, state="muted"))
                    t.invalidate("post:" + key)
            elif action == "fact":
                with self.db.tx(aid) as t:
                    t.fact(form["title"], form["body"], form["source"], rev)
            elif action == "media":
                asset = await asyncio.to_thread(image_asset, form["image"], form["alt"], form["source"])
                with self.db.tx(aid) as t:
                    require(sum(not r.get("removed") for r in t.rows("media")) < 12, "invalid")
                    t.put("media", uid(), asset)
            elif action == "case":
                title = form["title"].strip()
                require(0 < len(title) <= 160)
                with self.db.tx(aid) as t:
                    case = t.check("case", key, rev) if key else {}
                    if form.get("target"):
                        post = t.get("post", form["target"])
                        require(bool(post and post.get("inbox")), "stale")
                    t.put(
                        "case",
                        key or uid(),
                        dict(
                            case,
                            title=title,
                            due=due_time(form.get("due"), now),
                            state="open",
                            post=form.get("target") or case.get("post", ""),
                        ),
                    )
            elif action == "done":
                with self.db.tx(aid) as t:
                    t.put("case", key, dict(t.check("case", key, rev), state="done"))
            elif action == "compose":
                return self.draft(
                    aid,
                    form["text"],
                    title=form.get("title", ""),
                    target=form.get("target", ""),
                    fact=form.get("fact", ""),
                    media=form.get("media", ""),
                    key=key,
                    rev=rev,
                )
            elif action == "suggest":
                return await self.suggest(aid, form.get("topic", ""), form.get("target", ""), form.get("fact", ""))
            elif action in ("approve", "cancel"):
                return self.review(aid, key, rev, action, due_time(form.get("due"), now))
            elif action == "publish":
                return await self.publish(aid, key, rev)
            elif action == "reconcile":
                return await self.reconcile(aid, key, post_id(form["remote"]))
            elif action == "metrics":
                a = self.db.get(aid, "attempt", key)
                require(a and a["state"] == "sent")
                remote = xid(a["remote"])
                data = await self.api(
                    aid, "metrics", "/tweets/" + remote, params={"tweet.fields": "author_id,public_metrics"}
                )
                post = data.get("data", {})
                require(post.get("author_id") == info["user"] and post.get("id") == remote, "mismatch")
                with self.db.tx(aid) as t:
                    t.put("metrics", key, {k: int(v) for k, v in post.get("public_metrics", {}).items()})
            else:
                raise XError("invalid")

    async def tick(self, aid):
        async with self.locks[aid]:
            info = self.identity(aid)
            now = self.now()
            with self.db.tx(aid) as t:
                due = [r for r in t.rows("draft") if r["state"] == "scheduled" and r["due"] <= now]
            for d in sorted(due, key=lambda x: x["due"])[:4]:
                try:
                    await self.publish(aid, d["key"], d["rev"], scheduled=True)
                except XError as exc:
                    with self.db.tx(aid) as t:
                        item = t.get("draft", d["key"])
                        if item["state"] == "scheduled":
                            t.put("draft", d["key"], dict(item, state="stale", reason=str(exc)))
            status = self.db.get(aid, "poll") or {}
            if not info["auto"] or now < status.get("next", 0):
                return
            try:
                await self.sync(aid)
                status = {"next": now + 900, "failures": 0, "reason": "ok"}
            except XError as exc:
                fails = min(8, status.get("failures", 0) + 1)
                until = (self.db.get(aid, "rate", "mentions") or {}).get("until", 0)
                status = {"next": max(until, now + min(3600, 30 * 2**fails)), "failures": fails, "reason": str(exc)}
            with self.db.tx(aid) as t:
                t.put("poll", "main", status)

    async def worker(self, aid):
        while True:
            try:
                await self.tick(aid)
            except Exception as error:
                logger.warning("x_tick account=%s reason=%s", aid, type(error).__name__)
            await asyncio.sleep(30)

    async def supervise(self):
        try:
            while True:
                active = {
                    a.account_id
                    for a in self.repo.list("x")
                    if a.status == "active" and (self.db.get(a.account_id, "identity") or {}).get("active")
                }
                for aid, task in list(self.workers.items()):
                    if aid not in active or task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        self.workers.pop(aid)
                for aid in active - self.workers.keys():
                    self.workers[aid] = asyncio.create_task(self.worker(aid), name="x:" + aid)
                await asyncio.sleep(10)
        finally:
            for task in self.workers.values():
                task.cancel()
            await asyncio.gather(*self.workers.values(), return_exceptions=True)
            self.workers.clear()
