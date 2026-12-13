"""X API v2 account gateway. OAuth codes and PKCE challenges live only in this process."""

import asyncio
import os
import secrets
import time
from collections import defaultdict
from dataclasses import replace
from urllib.parse import urlsplit

import httpx

from src.business.x_discussion import FIELDS, ingest, xid
from src.business.x_journal import Journal, XError, require, uid
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    new_account_id,
    new_binding_id,
    new_connection_id,
)
from src.services.x_binding import find_x_binding
from src.services.x_oauth import XOAuth
from src.services.x_rate import XRateLimiter

API = "https://api.x.com/2"
CALLBACK = "/panel/x/callback"
BASE_SCOPES = {"tweet.read", "users.read"}
QUERY = {"tweet.fields": FIELDS, "expansions": "referenced_tweets.id", "user.fields": "username"}


class Staging:
    """XOAuth adapter: refresh rotates temporary copies first."""

    def __init__(self, client_id, secret):
        self.values = {"x_client_id": client_id, "x_client_secret": secret}

    def resolve(self, ref):
        return self.values.get(ref)

    def store(self, ref, value):
        self.values[ref] = value


class Gateway:
    def __init__(self, store, repo, vault, ai=None, *, client=None, clock=time.time, env=None):
        self.db = Journal(store, clock)
        self.repo, self.vault, self.clock, self.ai = repo, vault, clock, ai
        self.env = os.environ if env is None else env
        self.client = client or httpx.AsyncClient(timeout=20, follow_redirects=False)
        self.rate = XRateLimiter(clock=clock)
        self.locks = defaultdict(asyncio.Lock)
        self.pending = {}
        self.workers = {}
        self.bind_lock = asyncio.Lock()
        self.app_cap = self.number("X_APP_DAILY", 500)
        self.model_cap = self.number("X_MODEL_DAILY", 20)

    def number(self, name, default):
        try:
            return max(0, int(self.env.get("FLOWERIE_" + name, default)))
        except ValueError:
            return 0

    def now(self):
        return int(self.clock())

    @property
    def callback(self):
        return self.env.get("FLOWERIE_X_CALLBACK", "").strip()

    def oauth(self):
        stage = Staging(self.env.get("FLOWERIE_X_CLIENT_ID"), self.env.get("FLOWERIE_X_CLIENT_SECRET"))
        return XOAuth(self.client, stage, api_base=API, authorize_url="https://x.com/i/oauth2/authorize"), stage

    def identity(self, aid, *, active=True):
        account = self.repo.get(aid)
        info = self.db.get(aid, "identity")
        require(account and account.platform_id == "x" and info, "missing")
        if active:
            binding = find_x_binding(self.repo, aid)
            require(
                binding
                and str(binding.self_identity.get("user_id")) == info["user"]
                and account.status == "active"
                and info["active"],
                "offline",
            )
        return info

    def begin(self, session, aid="", mode="read"):
        dest = urlsplit(self.callback)
        require(
            dest.hostname
            and not dest.query
            and not dest.fragment
            and dest.path == CALLBACK
            and (
                dest.scheme == "https" or (dest.scheme == "http" and dest.hostname in ("localhost", "127.0.0.1", "::1"))
            )
            and self.env.get("FLOWERIE_X_CLIENT_ID"),
            "setup",
        )
        require(mode in ("read", "write", "media"))
        if aid:
            account = self.repo.get(aid)
            require(account and account.platform_id == "x", "missing")
        scopes = BASE_SCOPES | {"offline.access"}
        if mode != "read":
            scopes.add("tweet.write")
        if mode == "media":
            scopes.add("media.write")
        self.pending = {k: v for k, v in self.pending.items() if v["until"] > self.now()}
        require(len(self.pending) < 32, "busy")
        state = secrets.token_urlsafe(32)
        oauth, _ = self.oauth()
        start = oauth.authorization_url(self.callback, sorted(scopes), state)
        self.pending[state] = dict(
            aid=aid,
            session=session,
            until=self.now() + 300,
            verifier=start.code_verifier,
            callback=self.callback,
            scopes=scopes,
        )
        return start

    def receive(self, state, code):
        row = self.pending.get(state)
        require(row and row["until"] > self.now() and "code" not in row and 0 < len(code) < 4096, "expired")
        row["code"] = code

    async def finish(self, state, session):
        row = self.pending.get(state)
        require(
            row
            and row["until"] > self.now()
            and row["session"] == session
            and row.get("code")
            and row["callback"] == self.callback,
            "expired",
        )
        self.pending.pop(state)
        oauth, _ = self.oauth()
        result = await oauth.exchange_code(code=row["code"], redirect_uri=self.callback, code_verifier=row["verifier"])
        require(result.ok and BASE_SCOPES.issubset(result.scopes), "authorize")
        result.scopes = sorted(set(result.scopes) & row["scopes"])
        me = await self.client.get(API + "/users/me", headers={"Authorization": "Bearer " + result.access_token})
        require(me.status_code == 200, "authorize")
        user = me.json()["data"]
        remote = xid(user["id"])
        handle = str(user["username"])
        async with self.bind_lock:
            match = self.repo.get_binding_by_self("x", remote)
            aid = row["aid"] or (match.account_id if match else new_account_id())
            require(not match or match.account_id == aid, "identity")
            async with self.locks[aid]:
                previous = self.db.get(aid, "identity")
                binding = find_x_binding(self.repo, aid)
                require(not previous or previous["user"] == remote, "identity")
                require(not binding or str(binding.self_identity.get("user_id")) == remote, "identity")
                account = self.repo.get(aid)
                require(not row["aid"] or (account and account.platform_id == "x"), "identity")
                require(not account or binding or not self.repo.list_bindings(aid), "identity")
                conn = binding.connection_id if binding else new_connection_id()
                now = self.now()
                self.repo.upsert_platform(PlatformRecord("x", "X / Twitter", "x", "x", True))
                self.repo.upsert(
                    replace(account, status="active", updated_at=now)
                    if account
                    else AccountRecord(aid, "x", "@" + handle, created_at=now, updated_at=now)
                )
                self.repo.upsert_connection(
                    ConnectionRecord(
                        conn, "x_api", "x_api", label="@" + handle, status="online", created_at=now, updated_at=now
                    )
                )
                self.repo.upsert_binding(
                    AccountBinding(
                        binding.binding_id if binding else new_binding_id(),
                        aid,
                        conn,
                        self_identity={"platform": "x", "user_id": remote},
                    )
                )
                info = dict(
                    previous or {},
                    user=remote,
                    handle=handle,
                    generation=uid(),
                    active=True,
                    auto=False,
                    profile=(previous or {}).get("profile", "project"),
                    limit=(previous or {}).get("limit", 100),
                    model=False,
                    connection=conn,
                )
                self.tokens(aid, info, result, rebind=True)
        return aid

    def tokens(self, aid, info, result, *, rebind=False):
        # A refresh can reduce the permissions chosen in the panel, never widen them.
        scopes = set(result.scopes) if rebind else set(info["scopes"])
        if result.scopes:
            scopes.intersection_update(result.scopes)
        fresh = dict(info, expires=self.now() + int(result.expires_in or 7200), scopes=sorted(scopes))
        obsolete = []
        for key, value in (("access", result.access_token), ("refresh", result.refresh_token)):
            if value or rebind:
                if info.get(key):
                    obsolete.append(info[key])
                fresh[key] = self.vault.register("X " + key + " " + aid, "oauth_refresh", value) if value else ""
        with self.db.tx(aid) as t:
            if rebind:
                for draft in t.rows("draft"):
                    if draft["state"] not in {"sent", "cancelled", "unknown"}:
                        t.put("draft", draft["key"], dict(draft, state="stale"))
            t.put("identity", "main", fresh)
        for ref in obsolete:
            self.vault.delete(ref)

    def offline(self, aid, *, disconnect=False):
        info = self.identity(aid, active=False)
        with self.db.tx(aid) as t:
            t.put(
                "identity",
                "main",
                dict(
                    info,
                    active=False,
                    auto=False,
                    access="" if disconnect else info["access"],
                    refresh="" if disconnect else info["refresh"],
                    generation=uid(),
                ),
            )
            for draft in t.rows("draft"):
                if draft["state"] in {"scheduled", "approved", "partial"}:
                    t.put("draft", draft["key"], dict(draft, state="stale"))
        conn = self.repo.get_connection(info["connection"])
        if conn:
            self.repo.upsert_connection(replace(conn, status="offline"))
        if disconnect:
            for ref in (info["access"], info["refresh"]):
                if ref:
                    self.vault.delete(ref)

    async def access(self, aid):
        info = self.identity(aid)
        if info["expires"] <= self.now() + 45:
            oauth, stage = self.oauth()
            if info["refresh"]:
                stage.store(f"x:{aid}:refresh_token", self.vault.resolve(info["refresh"]))
            result = await oauth.refresh(aid)
            if not result.ok:
                if result.revoked:
                    self.offline(aid)
                raise XError("authorize")
            self.tokens(aid, info, result)
            info = self.identity(aid)
        token = self.vault.resolve(info["access"])
        require(token, "authorize")
        return token

    async def api(self, aid, endpoint, path, *, body=None, params=None, priority=False):
        token = await self.access(aid)
        info = self.identity(aid)
        require(BASE_SCOPES.issubset(info["scopes"]), "authorize")
        if body is not None:
            require(("media.write" if endpoint == "upload" else "tweet.write") in info["scopes"], "readonly")
        pause = self.db.get(aid, "rate", endpoint) or {}
        require(pause.get("until", 0) <= self.now(), "limited")
        reserve = 0 if priority else min(3, info["limit"] // 5)
        self.db.reserve(
            aid, endpoint, info["limit"] - reserve, self.app_cap - (0 if priority else min(5, self.app_cap // 10))
        )
        try:
            resp = await self.client.request(
                "POST" if body is not None else "GET",
                API + path,
                headers={"Authorization": "Bearer " + token},
                params=params,
                json=body,
            )
        except httpx.HTTPError as exc:
            raise XError("unknown" if endpoint == "publish" else "network") from exc
        self.rate.update(aid, endpoint, resp.headers)
        if resp.status_code == 429:
            self.rate.pause_on_429(aid, endpoint, resp.headers)
        if self.rate.is_paused(aid, endpoint):
            with self.db.tx(aid) as t:
                t.put("rate", endpoint, {"until": int(self.rate.snapshot()[aid + "|" + endpoint]["paused_until"])})
        if resp.status_code == 401:
            self.offline(aid)
            raise XError("authorize")
        if resp.status_code == 429:
            raise XError("limited")
        if resp.status_code in {404, 410}:
            raise XError("removed")
        if resp.status_code == 403:
            raise XError("forbidden")
        if resp.status_code >= 500 or resp.status_code == 408:
            raise XError("unknown" if endpoint == "publish" else "network")
        require(resp.is_success, "bad_request" if resp.status_code == 400 else "rejected")
        try:
            result = resp.json()
            require(isinstance(result, dict))
            return result
        except ValueError as exc:
            raise XError("unknown" if endpoint == "publish" else "network") from exc

    async def sync(self, aid):
        info = self.identity(aid)
        total = 0
        for _ in range(4):
            progress = self.db.get(aid, "sync") or {}
            params = dict(QUERY, max_results=25)
            if progress.get("since"):
                params["since_id"] = progress["since"]
            if progress.get("cursor"):
                params["pagination_token"] = progress["cursor"]
            try:
                result = await self.api(aid, "mentions", f"/users/{info['user']}/mentions", params=params)
            except XError as exc:
                if str(exc) == "bad_request" and progress.get("cursor"):
                    with self.db.tx(aid) as t:
                        t.put("sync", "main", dict(progress, cursor="", high=""))
                raise
            require("meta" in result and not result.get("errors"), "incomplete")
            rows = result.get("data", [])
            require(len(rows) == result["meta"].get("result_count", len(rows)), "incomplete")
            first = not progress.get("initialized")
            high = max([int(progress.get("high") or progress.get("since") or 0)] + [int(xid(p["id"])) for p in rows])
            cursor = "" if first else result["meta"].get("next_token", "")
            with self.db.tx(aid) as t:
                for post in sorted(rows, key=lambda p: int(p["id"])):
                    total += ingest(t, post, info, result.get("includes", {}).get("tweets", []), baseline=first)
                t.put(
                    "sync",
                    "main",
                    dict(
                        initialized=True,
                        since=progress.get("since", "") if cursor else str(high) if high else "",
                        cursor=cursor,
                        high=str(high) if cursor else "",
                        success=progress.get("success", 0) if cursor else self.now(),
                    ),
                )
            if not cursor:
                break
        return total

    async def lookup(self, aid, key, *, inbox=False, priority=True):
        info = self.identity(aid)
        key = xid(key)
        try:
            result = await self.api(aid, "lookup", "/tweets/" + key, params=QUERY, priority=priority)
            if not result.get("data") and any(
                e.get("type", "").endswith("resource-not-found") for e in result.get("errors", [])
            ):
                raise XError("removed")
            require(result.get("data", {}).get("id") == key, "incomplete")
        except XError as exc:
            if str(exc) in ("removed", "forbidden"):
                with self.db.tx(aid) as t:
                    old = t.get("post", key)
                    if old and not old.get("removed"):
                        if str(exc) == "removed":
                            t.forget("post", key, old["rev"])
                        else:
                            t.invalidate("post:" + key)
            raise
        with self.db.tx(aid) as t:
            ingest(t, result["data"], info, result.get("includes", {}).get("tweets", []), inbox=inbox)
            row = t.get("post", key)
        require(row and not row.get("removed"), "removed")
        return row

    async def close(self):
        for task in self.workers.values():
            task.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)
        await self.client.aclose()
