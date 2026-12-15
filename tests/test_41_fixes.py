"""Regression tests for the v4.1.0 audit fixes (handler + data wiring)."""
from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.business.fan_profile import FanProfiles
from src.business.insight_recorder import InsightRecorder
from src.business.media_share import MediaLibrary
from src.business.memory_decay import access_by_refs, touch
from src.business.qq_relations import Relations, score_sentiment
from src.business.reply_plan import Signal, TraceLog, plan
from src.business.shared import Owner, SharedMemory
from src.business.store import Room, Store
from src.business.x_trend import Mention, trend
from src.config import Settings
from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord, PlatformRecord
from src.identity.session import SessionKey
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer
from src.services.webui_render.platform_services import PlatformServices
from src.transport.webui_lifecycle import PLATFORM_SERVICES_KEY


class _Session:
    def __init__(self, external_id, conversation_type):
        self.external_id = external_id
        self.conversation_type = conversation_type
        self.session_key = "acc_00000000|%s|%s|" % (conversation_type, external_id)


class _Repo:
    def __init__(self, sessions=()):
        self.sessions = list(sessions)

    def list_sessions_by_account(self, account_id, limit=50):
        return self.sessions[:limit]


@pytest.fixture
def env(tmp_path):
    db = str(tmp_path / "config_store.db")
    services = PlatformServices(
        account_repo=AccountRepository(db),
        config_store=ConfigStore(db),
        credential_service=CredentialService(db),
    )
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="secret-key")
    config_service = ConfigService(config, SettingsRepository(str(tmp_path / "settings.db")))
    server = WebUIServer(config, config_service, data_dir=str(tmp_path / "webui"))
    store = Store(str(tmp_path / "workflows.db"))
    server._business_store = store
    server._business_repository = _Repo()
    app = server.build_app()
    app[PLATFORM_SERVICES_KEY] = services
    repo = services.account_repo
    repo.upsert_platform(PlatformRecord("qq", "QQ", "", "onebot", True))
    repo.upsert_connection(ConnectionRecord("conn_00000001", "forward_ws", "onebot11", "", "conn",
                                            "online", 0.0, 0.0))
    repo.upsert(AccountRecord("acc_00000001", "qq", "主号", "", "active", "", 0.0, 0.0))
    repo.upsert_binding(AccountBinding("bind_00000001", "acc_00000001", "conn_00000001", "both",
                                       {"platform": "qq", "user_id": "10001"}))
    token = server._issue_token()
    return {"services": services, "server": server, "app": app, "store": store,
            "token": token, "tmp": tmp_path, "config": config}


@pytest.fixture
async def client(env):
    async with TestClient(TestServer(env["app"])) as c:
        yield c


def _auth(env):
    return {"Authorization": "Bearer " + env["token"]}


@pytest.mark.asyncio
async def test_insight_page_shows_memory_trace_fans_trends(env, client):
    store = env["store"]
    room = Room("default", SessionKey("10001", "group", "123"))
    with store.transaction() as sql:
        sql("""INSERT INTO flowerie_facts(uid,owner,source,slot,body,protected,written,status,event)
               VALUES(?,?,?,?,?,?,?,'current',?)""",
            ("fact1", "owner-hash", room.key(), "field:饮品", "喜欢茉莉茶", 0, 1000.0, "ev1"))
    touch(store, "some-owner-key", "fact1", now=2000.0)
    assert access_by_refs(store, ["fact1"])["fact1"][1] == 1
    assert InsightRecorder(store).enabled
    sig = Signal(text="在吗", mentioned=True)
    TraceLog(store).record("r:" + "qq:10001", "qq:10001", sig, plan(sig))

    base = "/panel/platforms/qq/accounts/acc_00000001/insight"
    body = await (await client.get(base, headers=_auth(env))).text()
    assert "喜欢茉莉茶" in body and "1 次" in body
    body = await (await client.get(base + "?section=replies", headers=_auth(env))).text()
    assert "在吗" in body and "在叫它" in body
    FanProfiles(store).record("qq:10001", "fan1", kind="dm", text="想喝茶", now=1000.0)
    body = await (await client.get(base + "?section=fans", headers=_auth(env))).text()
    assert "fan1" in body
    import time as _time
    now = _time.time()
    with store.transaction() as sql:
        sql("""INSERT INTO flowerie_mentions(account,external_id,text,created,author)
               VALUES(?,?,?,?,?)""", ("qq:10001", "m1", "camera great", now - 100.0, "a1"))
        sql("""INSERT INTO flowerie_mentions(account,external_id,text,created,author)
               VALUES(?,?,?,?,?)""", ("qq:10001", "m2", "camera review", now - 90.0, "a2"))
    body = await (await client.get(base + "?section=trends", headers=_auth(env))).text()
    assert "camera" in body


@pytest.mark.asyncio
async def test_media_private_room_must_be_real_private_session(env, client):
    store = env["store"]
    env["server"]._business_repository = _Repo([
        _Session("group123", "group"),
        _Session("private456", "private"),
    ])
    lib = MediaLibrary(store)
    media = lib.register(b"secret", kind="image", origin_platform="qq",
                         origin_account="qq:acc_00000001", origin_room="", name="s.png",
                         private=True)
    assert lib.content(media.aid) == b"secret"
    # 同一字节换账号重新登记不能洗白
    other = lib.register(b"secret", kind="image", origin_platform="qq",
                         origin_account="qq:acc_other", origin_room="", name="x.png",
                         private=False)
    assert lib.get(media.aid).private is True
    assert lib.get(media.aid).origin_account == "qq:acc_00000001"
    assert other.aid == media.aid
    base = "/panel/platforms/qq/accounts/acc_00000001/media"
    form = {"action": "share", "aid": media.aid, "room": "group123", "private_room": "yes"}
    resp = await client.post(base, data=form, headers=_auth(env), allow_redirects=False)
    assert resp.status == 200
    assert "私密素材只能共享到私聊" in await resp.text()
    resp = await client.post(base, data=dict(form, room="private456"),
                             headers=_auth(env), allow_redirects=False)
    assert resp.status == 303


def test_shared_memory_lower_trust_model_cannot_overwrite_user(tmp_path):
    store = Store(str(tmp_path / "shared_memory.db"))
    try:
        cfg = type("C", (), {"MEMORY_ENABLED": True, "BOT_QQ": 10001})()
        sm = SharedMemory(store, None, cfg, clock=lambda: 1000.0)
        room = Room("default", SessionKey("10001", "private", "20001"))
        owner = Owner("default", "QQ", "10001", "20001")
        uid, _ = sm.save(owner, room, "饮品=红茶")
        rejected_uid, _ = sm.save(owner, room, "饮品=牛奶", source="model")
        assert rejected_uid == uid
        assert any(f.text == "饮品=红茶" and f.status == "current" for f in sm.read(owner, room))
    finally:
        store.close()


def test_relations_pseudo_peers_filtered_and_per_group_room(tmp_path):
    store = Store(str(tmp_path / "relations.db"))
    try:
        rel = Relations(store, clock=lambda: 1000.0)
        rel.record("qq:1|group:10", "u1", "bot", "reply", 1.0)
        rel.record("qq:1|group:11", "u1", "u2", "mention", 0.5)
        assert rel.top_pairs("qq:1") == [{"a": "u1", "b": "u2", "weight": 0.5, "hits": 1}]
        assert rel.room_mood("qq:1")["samples"] == 0
    finally:
        store.close()
    assert score_sentiment("今天不开心").polarity == -1
    assert score_sentiment("积累经验").polarity == 0


def test_chinese_trend_and_min_authors():
    words = [Mention("1", "今天天气很好", 1000.0, "a1"),
             Mention("2", "今天天气不错", 1001.0, "a2")]
    assert trend(words, window_seconds=10_000, now=2000.0)
    same_author = [Mention("1", "今天天气很好", 1000.0, "a1"),
                   Mention("2", "今天天气不错", 1001.0, "a1")]
    assert trend(same_author, window_seconds=10_000, now=2000.0, min_authors=2) == []

@pytest.mark.asyncio
async def test_config_page_masks_secret_and_audit_redacts(env, client):
    config_store = env["services"].config_store
    config_store.set("account", "acc_00000001", "DEEPSEEK_API_KEY", "sk-super-secret", actor="test")
    base = "/panel/platforms/qq/accounts/acc_00000001/config"
    body = await (await client.get(base, headers=_auth(env))).text()
    assert "sk-super-secret" not in body
    assert "redacted" in body
    revision = config_store.get_revision("account", "acc_00000001", "DEEPSEEK_API_KEY")
    resp = await client.post(base + "/save", headers=_auth(env), allow_redirects=False,
                             data={"key": "DEEPSEEK_API_KEY", "value": "", "revision": str(revision)})
    assert resp.status in (302, 303)
    assert config_store.get("account", "acc_00000001", "DEEPSEEK_API_KEY") == "sk-super-secret"
    resp = await client.post(base + "/save", headers=_auth(env), allow_redirects=False,
                             data={"key": "DEEPSEEK_API_KEY", "value": "sk-new-secret",
                                   "revision": str(revision)})
    assert resp.status in (302, 303)
    assert config_store.get("account", "acc_00000001", "DEEPSEEK_API_KEY") == "sk-new-secret"
    audit = config_store.audit_log("DEEPSEEK_API_KEY")
    assert all("sk-new-secret" not in str(row.get("new_value") or "") for row in audit)
    assert all("sk-super-secret" not in str(row.get("old_value") or "") for row in audit)


def test_plugin_file_path_rejects_traversal(tmp_path):
    from src.plugins.webui_host import PluginWebUIHost

    root = tmp_path / "plugins"
    root.mkdir()
    host = PluginWebUIHost(lambda: str(root), lambda pid: {}, lambda r: None, lambda pid: None, None)
    host.plugin_webui_dir("p1")
    victim = tmp_path / "victim.txt"
    victim.write_text("x")
    for bad in ("../../victim.txt", "../victim.txt", "/etc/passwd", "a/b.txt", ""):
        with pytest.raises(ValueError):
            host.plugin_webui_file_path("p1", bad)
    assert host.plugin_webui_file_path("p1", "ok.txt").endswith("ok.txt")
