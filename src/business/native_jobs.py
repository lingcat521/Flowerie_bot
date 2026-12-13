"""Explicit account-scoped publication, with durable pre-dispatch claims."""

import json
import os
import re
import time
from urllib.parse import urlsplit

import httpx

from .social import check, clean


def config(desk):
    prefix = "FLOWERIE_" + desk.platform.upper() + "_" + desk.account + "_"
    token = os.getenv(prefix + "TOKEN", "").strip()
    user = os.getenv(prefix + "USER_ID", "").strip()
    version = os.getenv(prefix + "VERSION", "").strip()
    if desk.platform == "instagram":
        if not re.fullmatch(r"[0-9]+", user) or not re.fullmatch(r"v[0-9]+[.][0-9]+", version):
            return None
    elif desk.platform != "feishu":
        return None
    elif not token:
        app = os.getenv(prefix + "APP_ID", "").strip()
        secret = os.getenv(prefix + "APP_SECRET", "").strip()
        return ("", app, secret) if app and secret else None
    return (token, user, version) if token else None


def listing(desk, page):
    with desk.repo.transaction() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT * FROM native_jobs WHERE platform=? AND account=? ORDER BY changed DESC,rowid DESC LIMIT 11 OFFSET ?",
                (desk.platform, desk.account, page * 10),
            )
        ]


async def dispatch(client, pid, creds, row):
    token, user, version = creds
    if pid == "feishu" and not token:
        # Obtain credentials before any document write. Authentication failures are safe to retry.
        try:
            auth = await client.post(
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": user, "app_secret": version},
            )
            auth.raise_for_status()
            info = auth.json()
            token = info["tenant_access_token"]
            check(
                info["code"] == 0
                and isinstance(token, str)
                and token.isascii()
                and token.isprintable()
                and token.strip()
            )
        except httpx.HTTPError, KeyError, TypeError, ValueError:
            return row["stage"], row["remote"], "rejected"
    headers = {"Authorization": "Bearer " + token}
    data = json.loads(row["content"])
    remote = row["remote"]
    if pid == "instagram":
        root = f"https://graph.instagram.com/{version}/"
        if not remote:
            media = data.get("media", "photo")
            fields = {"image_url": data["image"], "caption": data["text"]}
            if media == "reels":
                fields = {"video_url": data["image"], "media_type": "REELS", "caption": data["text"]}
            elif media == "stories":
                fields = {"image_url": data["image"], "media_type": "STORIES"}
            response = await client.post(root + user + "/media", headers=headers, data=fields)
        else:
            status = await client.get(root + remote, headers=headers, params={"fields": "status_code"})
            if status.status_code != 200:
                return "prepared", remote, "checkStatus"
            state = status.json()["status_code"]
            if state in ("ERROR", "EXPIRED"):
                return "draft", "", "expiredMedia"
            if state != "FINISHED":
                return "prepared", remote, "checkStatus"
            response = await client.post(root + user + "/media_publish", headers=headers, data={"creation_id": remote})
        if 400 <= response.status_code < 500 and response.status_code != 408:
            return row["stage"], remote, "rejected"
        response.raise_for_status()
        rid = str(response.json()["id"])
        check(re.fullmatch("[0-9]+", rid))
        return ("sent", remote, rid) if remote else ("prepared", rid, "")
    root = "https://open.feishu.cn/open-apis/docx/v1/documents"
    if not remote:
        response = await client.post(root, headers=headers, json={"title": data["title"]})
    else:
        block = {"block_type": 2, "text": {"elements": [{"text_run": {"content": data["text"]}}]}}
        response = await client.post(
            f"{root}/{remote}/blocks/{remote}/children", headers=headers, json={"children": [block], "index": -1}
        )
    response.raise_for_status()
    body = response.json()
    if body["code"] != 0:
        return row["stage"], remote, "rejected"
    if remote:
        return "sent", remote, remote
    rid = body["data"]["document"]["document_id"]
    check(re.fullmatch("[a-zA-Z0-9_-]+", rid))
    return "prepared", rid, ""


async def apply_job(desk, proof, form):
    pid, aid = desk.platform, desk.account
    check(pid in ("instagram", "feishu"))
    op = proof["action"]
    with desk.repo.transaction() as db:
        if op == "native_minutes":
            check(pid == "feishu")
            s = desk.read(proof["room"])
            check(s.version == proof["rev"] and s.head == proof["head"] and s.valid(), "stale")
            content = {"title": clean(form["title"], 100), "text": clean(s.data.get("draft", ""))}
            db.execute(
                "INSERT OR IGNORE INTO native_jobs VALUES(?,?,?,'draft',1,?,'',?,'')",
                (proof["uid"], pid, aid, json.dumps(content, ensure_ascii=False), time.time_ns()),
            )
            return
        if op == "native_add":
            content = {"title": clean(form["title"], 100), "text": clean(form["text"])}
            if pid == "instagram":
                image = clean(form["image"], 2048)
                url = urlsplit(image)
                check(url.scheme == "https" and url.hostname and not url.username and not url.fragment)
                media = form.get("media", "photo")
                check(media in ("photo", "reels", "stories"))
                content.update(image=image, media=media)
            db.execute(
                "INSERT OR IGNORE INTO native_jobs VALUES(?,?,?,'draft',1,?,'',?,'')",
                (proof["uid"], pid, aid, json.dumps(content, ensure_ascii=False), time.time_ns()),
            )
            return
        row = db.execute(
            "SELECT * FROM native_jobs WHERE uid=? AND platform=? AND account=? AND rev=?",
            (proof["uid"], pid, aid, proof["rev"]),
        ).fetchone()
        check(row, "stale")
        check(form.get("confirm") == "yes")
        if op == "native_archive":
            check(row["stage"] == "uncertain" and time.time_ns() - row["changed"] >= 300_000_000_000, "stale")
            db.execute(
                "UPDATE native_jobs SET stage='archived',rev=rev+1,changed=? WHERE uid=? AND rev=?",
                (time.time_ns(), row["uid"], row["rev"]),
            )
            return
        if op == "native_delete":
            check(row["stage"] in ("draft", "sent", "prepared", "archived"))
            db.execute("DELETE FROM native_jobs WHERE uid=? AND rev=?", (row["uid"], row["rev"]))
            return
        creds = config(desk)
        check(
            creds
            and op == ("native_prepare" if row["stage"] == "draft" else "native_commit")
            and row["stage"] in ("draft", "prepared"),
            "stale",
        )
        check(
            db.execute(
                "UPDATE native_jobs SET stage='uncertain',rev=rev+1,result='',changed=? WHERE uid=? AND rev=?",
                (time.time_ns(), row["uid"], row["rev"]),
            ).rowcount,
            "stale",
        )
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            stage, remote, result = await dispatch(client, pid, creds, row)
    except httpx.HTTPError, KeyError, ValueError, TypeError, UnicodeError:
        return
    with desk.repo.transaction() as db:
        db.execute(
            "UPDATE native_jobs SET stage=?,remote=?,result=?,rev=rev+1,changed=? WHERE uid=? AND rev=?",
            (stage, remote, result, time.time_ns(), row["uid"], row["rev"] + 1),
        )
