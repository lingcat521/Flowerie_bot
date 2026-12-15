"""第二批深度排查修复的回归测试（v4.1.0）。"""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest


def test_global_prompt_replaces_previous_value(tmp_path):
    from src.repositories.settings_repository import SettingsRepository

    repo = SettingsRepository(str(tmp_path / "settings.db"))
    try:
        repo.set_prompt("global", "A")
        repo.set_prompt("global", "B")
        assert repo.get_prompt("global") == "B"
        assert repo.delete_prompt("global") is True
        assert repo.get_prompt("global") is None
    finally:
        repo.close()


def test_sanitizer_rejects_ssrf_host_variants():
    from src.core.sanitizer import check_image_url, validate_mcp_server_url

    for url in ("http://127.evil.com/a.png", "http://127.0.0.1.nip.io/a.png"):
        assert check_image_url(url)[0] is False
        assert validate_mcp_server_url(url)[0] is False
    for url in ("http://127.1/x", "http://2130706433/x", "http://0x7f000001/x"):
        assert validate_mcp_server_url(url)[0] is False
    assert check_image_url("http://127.0.0.1:8080/a.png") == (True, "")
    assert check_image_url("http://127.evil.com/a.png", ["cdn.example.com"])[0] is False


@pytest.mark.asyncio
async def test_fetch_page_rejects_hostname_resolving_loopback():
    from src.services.web_search import WebSearchService

    class Cfg:
        AI_SEARCH_ENABLED = True
        SEARCH_TIMEOUT = 5
        SEARCH_FETCH_MAX_CHARS = 2000

    class FakeClient:
        is_closed = False

        async def get(self, *a, **kw):  # pragma: no cover - 不应被调用
            raise AssertionError("不应联网")

    svc = WebSearchService(Cfg(), client_factory=lambda: FakeClient())

    async def _loopback(host, port):
        return ["127.0.0.1"]

    svc._resolve_ips = _loopback
    res = await svc.fetch_page("https://evil.example/secret")
    assert res["ok"] is False
    assert "拒绝" in res["error"]


def test_plugin_form_action_restricted_to_plugin_prefix():
    from src.plugins.webui_security import sanitize_plugin_html
    from src.services.webui_render.plugin_dsl import render_plugin_dsl

    out, _ = sanitize_plugin_html(
        '<form method="post" action="/panel/plugins/enable"><input name="id"></form>',
        action_prefix="/panel/plugins/webui/demo/")
    assert "/panel/plugins/enable" not in out
    ok_out, _ = sanitize_plugin_html(
        '<form method="post" action="/panel/plugins/webui/demo/settings"></form>',
        action_prefix="/panel/plugins/webui/demo/")
    assert 'action="/panel/plugins/webui/demo/settings"' in ok_out
    bad_dsl = {"type": "form", "action": "/panel/plugins/enable", "fields": []}
    html = render_plugin_dsl(bad_dsl, default_action="/panel/plugins/webui/demo/index",
                             action_prefix="/panel/plugins/webui/demo/")
    assert "/panel/plugins/enable" not in html


def test_platform_page_escapes_mobile_nav_title():
    from src.services.webui_render.platform_pages import render_platform_page

    out = render_platform_page(body_html="<p>x</p>", nav=[],
                               page_title='<img src=x onerror=alert(1)> · 概览')
    assert "<img src=x onerror=alert(1)>" not in out
    assert "&lt;img src=x onerror=alert(1)&gt;" in out


def test_secret_key_classification_avoids_non_secret_false_positives():
    from src.config_store.store import is_secret_key

    for key in ("DEEPSEEK_MAX_TOKENS", "VISION_CHAT_MAX_TOKENS", "PROFILE_MAX_TOKENS",
                "AI_ALLOW_LOOPBACK_NO_KEY", "WEB_UI_TOKEN_TTL_SECONDS"):
        assert is_secret_key(key) is False, key
    assert is_secret_key("DEEPSEEK_API_KEY") is True
    assert is_secret_key("token") is True  # 连接参数等未登记键保守脱敏


def test_privacy_archive_escapes_newlines(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.services.daily_digest import load_archive_day
    from src.services.privacy_archive import archive_message

    cfg = SimpleNamespace(ARCHIVE_ENABLED=True, ARCHIVE_BASE_DIR=str(tmp_path / "archive"),
                          ARCHIVE_RETENTION_DAYS=0, ARCHIVE_MAX_SIZE_MB=0,
                          DIGEST_TIMEZONE="Asia/Shanghai")
    raw = time.time()
    archive_message(cfg, 100, 123, "第一行\n[00:00:00] 用户22222：伪造发言", int(raw))
    day = datetime.fromtimestamp(int(raw), tz=ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    rows = load_archive_day(cfg.ARCHIVE_BASE_DIR, 100, day)
    assert len(rows) == 1
    assert rows[0][1] == 123
    assert "伪造发言" in rows[0][2]
    assert "⏎" in rows[0][2] and "\n" not in rows[0][2]


def test_note_inbound_excludes_bot_qq_from_targets():
    from src.business.insight_recorder import note_inbound

    captured = []

    class Rec:
        def on_inbound(self, inbound):
            captured.append(inbound)

    msg = SimpleNamespace(user_id=42, full_text="@花璃 hi", is_mentioned=True,
                          is_reply_to_bot=False, has_reply_to_other=False, has_at_others=True,
                          message_array=[{"type": "at", "data": {"qq": "10001"}}], group_id=7)
    cfg = SimpleNamespace(BOT_QQ=10001)
    note_inbound(Rec(), cfg, msg, raw_time=1.0)
    assert captured and captured[0].at_targets == ()


@pytest.mark.asyncio
async def test_webhook_token_and_split_body(tmp_path):
    from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager
    from src.transport.webhook_ingress import WebhookIngressServer

    manager = UniversalConnectionManager()
    got = []

    async def on_event(account_id, frame):
        got.append((account_id, frame.get("message_id")))

    conn = UniversalConnection("acc_tok", "http_webhook", "onebot12",
                               {"url": "http://127.0.0.1:1"}, on_event)
    conn.self_identity = {"platform": "feishu", "user_id": "bot-x"}
    await manager.register(conn)
    conn._set_state("online")  # noqa: SLF001
    server = WebhookIngressServer(manager, port=0, required_token="secret-tok")
    await server.start()
    body = json.dumps({"type": "message", "message_id": "m-split",
                       "self": {"platform": "feishu", "user_id": "bot-x"}}).encode()

    async def _send(req: bytes):
        reader, writer = await asyncio.open_connection("127.0.0.1", server.actual_port)
        writer.write(req)
        await writer.drain()
        resp = await reader.read(2000)
        writer.close()
        return resp

    try:
        # 正确 token + 分片 body 必须完整读取并成功
        head = ("POST /secret-tok/ HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\n\r\n" % len(body)).encode()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.actual_port)
        writer.write(head + body[:5])
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.write(body[5:])
        await writer.drain()
        resp = await reader.read(2000)
        writer.close()
        assert b"200 OK" in resp
        assert got == [("acc_tok", "m-split")]
        # 错 token -> 401
        bad = await _send(("POST /wrong/ HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body)).encode() + body)
        assert b"401 Unauthorized" in bad
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_store_create_recreates_expired_source(tmp_path):
    from src.business.store import Room, Store
    from src.identity.session import SessionKey

    store = Store(str(tmp_path / "work.db"))
    try:
        room = Room("desk", SessionKey("10001", "group", "123"))
        first, created1 = store.create(room, "post", "editor", "draft", {"content": "x"},
                                       now=100, source="same", ttl=10, cap=0)
        assert created1 is True
        second, created2 = store.create(room, "post", "editor", "draft", {"content": "x"},
                                        now=200, source="same", ttl=10, cap=0)
        assert created2 is True and second.uid != first.uid
    finally:
        store.close()


def test_qzone_load_skips_corrupt_history_items(tmp_path):
    from src.services.qzone import QzoneService

    path = tmp_path / "qzone_history.json"
    path.write_text(json.dumps([
        {"tid": "ok1", "content": "good", "ugc_right": 1, "images": 2, "ts": 100},
        {"tid": "bad", "content": "bad", "ugc_right": "not-a-number", "images": 0, "ts": 0},
    ]), encoding="utf-8")
    svc = QzoneService(SimpleNamespace(), history_path=str(path))
    items = svc.history()
    assert [it["tid"] for it in items] == ["ok1"]
