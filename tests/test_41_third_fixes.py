"""第三批深度排查修复的回归测试。"""

import os
from types import SimpleNamespace

import pytest


def test_identity_rejects_trailing_newline_and_overlong():
    from src.identity.models import validate_external_id

    assert validate_external_id("abc") is True
    assert validate_external_id("abc\n") is False
    assert validate_external_id("a" * 128) is True
    assert validate_external_id("a" * 128 + "\n") is False


def test_pinned_request_target_preserves_host_and_sni():
    from src.core.sanitizer import build_pinned_request_target

    url, headers, ext = build_pinned_request_target(
        "https://api.example.com:8443/v1/x?q=1", "203.0.113.7")
    assert url == "https://203.0.113.7:8443/v1/x?q=1"
    assert headers == {"Host": "api.example.com:8443"}
    assert ext == {"sni_hostname": "api.example.com"}
    http_url, http_headers, http_ext = build_pinned_request_target(
        "http://example.com/a", "203.0.113.7")
    assert http_url == "http://203.0.113.7/a"
    assert http_headers == {"Host": "example.com"} and http_ext == {}


def test_plugin_upload_rejects_dangling_symlink(tmp_path):
    from src.plugins.webui_host import PluginWebUIHost

    root = tmp_path / "plugins"
    root.mkdir()
    fake_host = PluginWebUIHost(lambda: str(root), lambda pid: None, lambda r: None,
                                lambda pid: None, lambda *a, **k: None)
    wdir = fake_host.plugin_webui_dir("demo")
    outside = tmp_path / "outside.txt"
    os.symlink(str(outside), os.path.join(wdir, "pwn.txt"))
    with pytest.raises(ValueError):
        fake_host.webui_save_upload("demo", "pwn.txt", b"owned")
    assert not outside.exists()


def test_plugin_url_control_chars_rejected():
    from src.plugins.webui_security import _safe_url, sanitize_plugin_html

    assert _safe_url("\x01javascript:alert(1)") == ""
    out, rep = sanitize_plugin_html('<a href="\x01javascript:alert(1)">x</a>')
    assert "javascript:" not in out and rep


def test_manifest_rejects_redos_and_accepts_any_of():
    from src.plugins.manifest import PluginManifest, PluginManifestError

    actions = [{"type": "log", "payload": {"message": "x"}}]
    with pytest.raises(PluginManifestError):
        PluginManifest._validate_declarations([
            {"event": "message", "match": {"text_regex": "^(a+)+$"}, "actions": actions}])
    parsed = PluginManifest._validate_declarations([
        {"event": "message",
         "match": {"any_of": [{"text_contains": "a"}, {"text_contains": "b"}],
                   "group_id": 1},
         "actions": actions}])
    assert parsed and "any_of" in parsed[0]["match"]


def test_declarative_command_checks_other_conditions():
    from src.plugins.manager import PluginManager

    m = PluginManager.__new__(PluginManager)
    assert m._rule_matches({"command": "ping", "group_id": 999},
                           {"text": "/ping", "group_id": 123}) is False
    assert m._rule_matches({"command": "ping", "group_id": 123},
                           {"text": "/ping", "group_id": 123}) is True


@pytest.mark.asyncio
async def test_local_path_fetcher_requires_allowed_roots(tmp_path):
    from src.adapters.resource import LocalPathFetcher, ResourceRef

    p = tmp_path / "a.txt"
    p.write_bytes(b"data")
    assert await LocalPathFetcher().fetch(ResourceRef.from_local_path(str(p))) == (b"", False)
    assert await LocalPathFetcher(allowed_roots=[str(tmp_path)]).fetch(
        ResourceRef.from_local_path(str(p))) == (b"data", True)
    outside = tmp_path.parent / "outside.txt"
    outside.write_bytes(b"secret")
    assert await LocalPathFetcher(allowed_roots=[str(tmp_path)]).fetch(
        ResourceRef.from_local_path(str(outside))) == (b"", False)


def test_budget_refund_guards_repeat_and_period_change():
    from src.core.budget_manager import BudgetManager
    from src.models import GlobalState

    cfg = SimpleNamespace(USER_AI_CALL_MIN_INTERVAL=10, DAILY_AI_CALL_BUDGET=100,
                          GROUP_DAILY_AI_CALL_BUDGET=100)
    gs = GlobalState()
    bm = BudgetManager(cfg, gs, None)
    assert bm.check(1, 7) == (True, "")
    assert gs.ai_budget_count == 1
    bm.refund(1, 7)
    assert gs.ai_budget_count == 0
    bm.refund(1, 7)  # 重复退款无效
    assert gs.ai_budget_count == 0
    assert bm.check(1, 7) == (True, "")
    gs.ai_budget_date = "2000-01-01"  # 模拟跨期（如回拨/跨天）
    before = gs.ai_budget_count
    bm.refund(1, 7)
    assert gs.ai_budget_count == before


def test_account_scope_routes_temp_scope():
    from src.adapters.proto import InternalEvent
    from src.core.account_scope import AccountRouter, AccountScope

    router = AccountRouter()
    scope = AccountScope("acc", "qq", sender=None, config=SimpleNamespace())
    ev = InternalEvent(kind="message", scope="temp", scene="temp", actor_id=42)
    key = router.session_key_for(scope, ev)
    assert key is not None and key.conversation_type == "temp" and key.external_id == "42"


def test_milky_notice_keeps_group_and_actor():
    from src.adapters.milky_parser import parse_milky_event

    ev = parse_milky_event({
        "time": 1700000000, "self_id": 10001, "event_type": "message_recall",
        "data": {"message_seq": 2001, "group_id": 123456, "user_id": 456789,
                 "operator_id": 789}})
    assert ev.kind == "notice" and ev.group_id == 123456 and ev.actor_id == 456789


@pytest.mark.asyncio
async def test_webui_csrf_middleware_requires_same_origin_for_cookie_writes():
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from src.services.web_ui import webui_csrf_middleware

    async def handler(request):
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[webui_csrf_middleware])
    app.router.add_post("/x", handler)
    async with TestClient(TestServer(app)) as client:
        cookies = {"fb_token": "tok"}
        r1 = await client.post("/x", cookies=cookies, headers={})
        assert r1.status == 403
        r2 = await client.post("/x", cookies=cookies,
                               headers={"Sec-Fetch-Site": "same-origin"})
        assert r2.status == 200
