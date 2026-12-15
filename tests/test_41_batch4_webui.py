"""第四批审计 WebUI 修复回归测试（batch4 webui 范围）。

覆盖：
- audit4_webui F1/F2/F4/F5/F6/F7/F8
- audit4_webui2 F4/F5
- audit4_webui3 #2/#3/#4/#5
- audit4_security S1（WebUI 出口）/S2/S3/S4（x_panel 侧）
"""
import json
import os
import zipfile
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.config_store.credentials import CredentialService
from src.config_store.schema import SCOPE_ACCOUNT, SCOPE_GLOBAL
from src.config_store.store import ConfigStore
from src.identity.models import AccountRecord, PlatformRecord
from src.plugins.app_deploy import DeploymentEngine
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer
from src.services.webui_panels.auth_panel import _request_is_https
from src.services.webui_panels.nickname_panel import apply_nicknames_form
from src.services.webui_render.nicknames import render_nicknames_tab
from src.services.webui_render.platform_pages import account_page_url
from src.services.webui_render.social_panel import View as SocialView
from src.services.webui_render.util import parse_ascii_int
from src.services.webui_render.workspace_style import workspace_page_kind
from src.transport.webui_lifecycle import APP_DEPLOY_ENGINE_KEY, PLATFORM_SERVICES_KEY


def _settings(**overrides):
    base = {
        "BOT_QQ": 10001,
        "DEEPSEEK_API_KEY": "test-batch4-key-123456",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def _make_web_server(tmp_path, *, data_name="webui", repo=None, **overrides):
    os.makedirs(str(tmp_path), exist_ok=True)
    cfg = _settings(**overrides)
    repository = repo or SettingsRepository(str(tmp_path / "settings.db"))
    service = ConfigService(cfg, repository, env_path=str(tmp_path / ".env"))
    server = WebUIServer(cfg, service, data_dir=str(tmp_path / data_name))
    return server, repository


@pytest.fixture
async def platform_bundle(tmp_path):
    """三库 + 平台服务 + qq 平台夹具。"""
    from src.services.webui_render.platform_services import PlatformServices

    db = str(tmp_path / "config_store.db")
    services = PlatformServices(
        account_repo=AccountRepository(db),
        config_store=ConfigStore(db),
        credential_service=CredentialService(db),
    )
    cfg = _settings()
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(cfg, repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(cfg, config_service, data_dir=str(tmp_path / "webui"))
    services.account_repo.upsert_platform(PlatformRecord(
        platform_id="qq", display_name="QQ", icon="🐧", kind="onebot", built_in=True))
    app = server.build_app()
    app[PLATFORM_SERVICES_KEY] = services
    token = server._issue_token()
    async with TestClient(TestServer(app)) as client:
        yield {"client": client, "services": services, "server": server,
               "token": token, "tmp": tmp_path}
    repo.close()


def _seed_account(services, platform_id, display_name, index):
    account = AccountRecord(
        account_id=f"acc_{index:08x}", platform_id=platform_id,
        display_name=display_name, account_type="", status="active",
        note="", created_at=1.0, updated_at=1.0,
    )
    services.account_repo.upsert(account)
    return account


def _auth(bundle):
    return {"Authorization": "Bearer " + bundle["token"]}


# ---------- audit4_webui F1/F7/F8：API 注册 CSRF 与畸形 JSON ----------


async def test_api_register_cross_site_and_non_json_blocked(tmp_path):
    server, repo = _make_web_server(tmp_path)
    try:
        assert server.config_service.admin_initialized() is False
        async with TestClient(TestServer(server.build_app())) as client:
            payload = '{"username":"attacker","password":"newpass123"}'
            r = await client.post(
                "/api/register", data=payload,
                headers={"Content-Type": "text/plain",
                         "Origin": "http://evil.example",
                         "Sec-Fetch-Site": "cross-site"})
            assert r.status == 403
            assert server.config_service.admin_initialized() is False

            # 同源但 text/plain 简单请求形态：JSON 接口拒绝非 JSON Content-Type
            r = await client.post(
                "/api/register", data=payload,
                headers={"Content-Type": "text/plain",
                         "Sec-Fetch-Site": "same-origin"})
            assert r.status == 400
            assert server.config_service.admin_initialized() is False

            # 合法 JSON 对象 + 同源证明仍可完成首次注册
            r = await client.post(
                "/api/register",
                data='{"username":"boss","password":"newpass123"}',
                headers={"Content-Type": "application/json",
                         "Sec-Fetch-Site": "same-origin"})
            assert r.status == 200
            assert server.config_service.admin_initialized() is True
    finally:
        repo.close()


async def test_api_json_endpoints_reject_bad_utf8_and_non_object(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    try:
        async with TestClient(TestServer(server.build_app())) as client:
            for body in (b"\xff\xfe", b"[]", b"null", b'"text"'):
                r = await client.post("/api/login", data=body,
                                      headers={"Content-Type": "application/json"})
                assert r.status == 400, body
            token = server._issue_token()
            r = await client.put(
                "/api/config", data=b"[]",
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + token})
            assert r.status == 400
            r = await client.post(
                "/api/login", json={"username": "admin", "password": "secret123"})
            assert r.status == 200
    finally:
        repo.close()


async def test_malformed_origin_returns_403_not_500(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    try:
        async with TestClient(TestServer(server.build_app())) as client:
            r = await client.post(
                "/panel/login", data={"username": "admin", "password": "secret123"},
                headers={"Sec-Fetch-Site": "same-origin"}, allow_redirects=False)
            assert r.status == 302
            r = await client.post(
                "/panel/save", data={"key": "BOT_NICKNAME", "value": "x"},
                headers={"Origin": "http://["}, allow_redirects=False)
            assert r.status == 403
            r = await client.post(
                "/panel/save", data={"key": "BOT_NICKNAME", "value": "x"},
                headers={"Referer": "http://["}, allow_redirects=False)
            assert r.status == 403
    finally:
        repo.close()


# ---------- audit4_webui F2：LAN 明文 HTTP Cookie 不强制 Secure ----------


async def test_lan_http_login_cookie_not_secure(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123",
        WEB_UI_ALLOW_LAN=True)
    try:
        async with TestClient(TestServer(server.build_app())) as client:
            r = await client.post(
                "/panel/login", data={"username": "admin", "password": "secret123"},
                headers={"Sec-Fetch-Site": "same-origin"}, allow_redirects=False)
            assert r.status == 302
            cookie = r.headers.get("Set-Cookie", "")
            assert "fb_token=" in cookie
            assert "Secure" not in cookie
            # 浏览器在明文 HTTP 下回传 Cookie 能正常进入面板
            page = await client.get("/panel")
            assert page.status == 200
    finally:
        repo.close()

    class _Req:
        def __init__(self, secure=False, scheme="http", headers=None):
            self.secure = secure
            self.scheme = scheme
            self.headers = headers or {}

    assert _request_is_https(_Req(secure=True, scheme="https"), SimpleNamespace()) is True
    assert _request_is_https(_Req(scheme="https"), SimpleNamespace()) is True
    proxy_req = _Req(headers={"X-Forwarded-Proto": "https"})
    assert _request_is_https(proxy_req, SimpleNamespace(WEB_UI_TRUST_PROXY=False)) is False
    assert _request_is_https(proxy_req, SimpleNamespace(WEB_UI_TRUST_PROXY=True)) is True


# ---------- audit4_webui F4：登出仅 POST 且受 CSRF 保护 ----------


async def test_logout_is_post_only_and_csrf_protected(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    try:
        async with TestClient(TestServer(server.build_app())) as client:
            r = await client.post(
                "/panel/login", data={"username": "admin", "password": "secret123"},
                headers={"Sec-Fetch-Site": "same-origin"}, allow_redirects=False)
            assert r.status == 302
            page = await client.get("/panel")
            html = await page.text()
            assert 'method="post" action="/panel/logout"' in html
            assert 'href="/panel/logout"' not in html

            r = await client.get("/panel/logout", allow_redirects=False)
            assert r.status in (404, 405)
            assert (await client.get("/api/status")).status == 200

            r = await client.post("/panel/logout",
                                  headers={"Sec-Fetch-Site": "cross-site"},
                                  allow_redirects=False)
            assert r.status == 403
            assert (await client.get("/api/status")).status == 200

            r = await client.post("/panel/logout",
                                  headers={"Sec-Fetch-Site": "same-origin"},
                                  allow_redirects=False)
            assert r.status == 302 and r.headers["Location"] == "/panel"
            assert (await client.get("/api/status")).status == 401
    finally:
        repo.close()


# ---------- audit4_webui F5：Unicode 数字/超长数字不再 500 ----------


def test_parse_ascii_int_rejects_unicode_and_huge():
    assert parse_ascii_int("123") == 123
    assert parse_ascii_int("²") is None
    assert parse_ascii_int("①") is None
    assert parse_ascii_int("9" * 5000) is None
    assert parse_ascii_int("-5", allow_negative=True) == -5
    assert parse_ascii_int("-5") is None
    assert parse_ascii_int("", default=None) is None


async def test_panel_unicode_digits_do_not_500(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    try:
        token = server._issue_token()
        headers = {"Authorization": "Bearer " + token}
        async with TestClient(TestServer(server.build_app())) as client:
            for url in (
                "/panel?tab=knowledge&gid=%C2%B2",
                "/panel?tab=profiles&gid=%C2%B2",
                "/panel?tab=persona&prompt_gid=%C2%B2",
                "/panel?tab=persona&gid=%E2%91%A0",
            ):
                r = await client.get(url, headers=headers)
                assert r.status == 200, url
            r = await client.post("/panel/knowledge/view",
                                  data={"group_id": "²"}, headers=headers,
                                  allow_redirects=False)
            assert r.status == 302 and "err=1" in r.headers.get("Location", "")
            r = await client.post("/panel/persona/group",
                                  data={"group_id": "²"}, headers=headers,
                                  allow_redirects=False)
            assert r.status == 302 and "err=1" in r.headers.get("Location", "")
            r = await client.post("/panel/private/allowlist",
                                  data={"qqs": "²"}, headers=headers,
                                  allow_redirects=False)
            assert r.status == 302 and "err=1" in r.headers.get("Location", "")
    finally:
        repo.close()


# ---------- audit4_security S1：/api/config 脱敏 MCP_SERVERS ----------


async def test_api_config_redacts_mcp_servers_and_no_store(tmp_path):
    server, repo = _make_web_server(
        tmp_path, WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    secret = "sk-mcp-SUPER-SECRET-TOKEN-123"
    try:
        repo.set_config("MCP_SERVERS", json.dumps([{
            "name": "internal", "url": "https://example.org/mcp", "enabled": True,
            "auth": {"type": "bearer", "token": secret},
        }]))
        token = server._issue_token()
        async with TestClient(TestServer(server.build_app())) as client:
            r = await client.get("/api/config",
                                 headers={"Authorization": "Bearer " + token})
            assert r.status == 200
            assert r.headers.get("Cache-Control") == "no-store"
            data = await r.json()
            mcp = next(c for c in data["configs"] if c["key"] == "MCP_SERVERS")
            assert secret not in json.dumps(mcp, ensure_ascii=False)
            assert "redacted" in json.dumps(mcp, ensure_ascii=False)
    finally:
        repo.close()


# ---------- audit4_webui2 F4/F5：workspace_page_kind 与飞书 message_id 转义 ----------


def test_workspace_page_kind_fixed_route_positions():
    cases = {
        "/panel/platforms/apps/accounts/acc_12345678/overview": "account-overview",
        "/panel/platforms/system/accounts/acc_12345678/overview": "account-overview",
        "/panel/platforms/accounts/accounts/acc_12345678/config": "config",
        "/panel/platforms/qq/accounts/acc_12345678/overview": "account-overview",
        "/panel/platforms/qq/accounts/acc_12345678/connections/new": "connection-new",
        "/panel/platforms/qq/accounts/acc_12345678/chats/pending": "chats",
        "/panel/platforms/apps": "platform",
        "/panel/platforms/new": "account-new",
        "/panel/apps": "apps",
        "/panel/apps/demo/upgrade/confirm": "upgrade",
        "/panel/apps/upgrade": "app-detail",
        "/panel/system/config": "system",
    }
    for path, expected in cases.items():
        assert workspace_page_kind(path) == expected, path


def test_social_feishu_message_id_escaped():
    class _Request:
        headers = {"Authorization": "Bearer token"}
        cookies = {}

        def __init__(self, query=None):
            self.query = query or {}

    class _Desk:
        platform = "feishu"
        account = "acc_00000001"

    class _Key:
        def composite(self):
            return "room-1"

    payload = 'om_1" autofocus onfocus="alert(1)'
    snap = SimpleNamespace(
        data={"sources": []},
        messages=[{
            "message_id": payload, "text": "hello", "content_type": "text",
            "created_at": 1700000000,
        }],
        state="open", receipt=None, version=1, head="", key=_Key(),
    )
    view = SocialView(_Request(), _Desk(), SimpleNamespace(status="active", display_name="飞书号"), True)
    html = view.feishu(snap)
    assert 'value="om_1" autofocus' not in html
    assert 'onfocus="alert(1)"' not in html
    assert "&quot; autofocus onfocus=&quot;" in html


# ---------- audit4_security S3：群昵称 datalist 转义 ----------


def test_nicknames_datalist_escapes_group_ids():
    payload = '123"><img src=x onerror=alert(1)>'
    html = render_nicknames_tab({}, "", group_ids=[payload])
    assert payload not in html
    assert "<img" not in html
    assert '<option value="123&quot;&gt;&lt;img' in html


def test_nicknames_unicode_digit_keys_do_not_crash():
    class _Store:
        def __init__(self):
            self.calls = []

        def set(self, *args):
            self.calls.append(args)

    store = _Store()
    assert apply_nicknames_form(store, {"nick_²": "x", "group_id": "²", "nickname": "y"}) == 0
    assert store.calls == []
    html = render_nicknames_tab({"²": "x", "123:persona1": "y"}, "默认")
    assert "群 ²" in html and "群 123" in html


# ---------- audit4_webui3 #4/#5：平台选择器/账号 URL/平台 ID ----------


def test_account_page_url_rejects_traversal():
    with pytest.raises(ValueError):
        account_page_url("qq", "acc_00000001", "../../../../panel/logout")
    with pytest.raises(ValueError):
        account_page_url("qq", "acc_00000001", "connections/../logout")
    with pytest.raises(ValueError):
        account_page_url("qq", "acc_00000001", "a\\\\b")
    assert account_page_url("qq", "acc_00000001", "connections/new").endswith(
        "/accounts/acc_00000001/connections/new")


async def test_platform_selector_and_custom_platform_validation(platform_bundle):
    client = platform_bundle["client"]
    services = platform_bundle["services"]
    headers = _auth(platform_bundle)
    account = _seed_account(services, "qq", "主号", 1)

    # 单账号：page 遍历参数被白名单收敛到 overview
    r = await client.get("/panel/platforms/qq/accounts?page=../../../../panel/logout",
                         headers=headers, allow_redirects=False)
    assert r.status == 302
    location = r.headers["Location"]
    assert location == f"/panel/platforms/qq/accounts/{account.account_id}/overview"
    assert ".." not in location and "logout" not in location
    r = await client.get("/panel/platforms/qq/accounts?page=chats",
                         headers=headers, allow_redirects=False)
    assert r.status == 302
    assert r.headers["Location"].endswith(f"/accounts/{account.account_id}/chats")

    # 多账号：选择器同样不使用恶意 page
    _seed_account(services, "qq", "小号", 2)
    r = await client.get("/panel/platforms/qq/accounts?page=../../../../panel/logout",
                         headers=headers)
    body = await r.text()
    assert r.status == 200 and "选择账号" in body
    assert "../../" not in body and "page=.." not in body
    assert f"/accounts/{account.account_id}/overview" in body

    # 平台工作区使用 POST 登出表单
    r = await client.get(f"/panel/platforms/qq/accounts/{account.account_id}/overview",
                         headers=headers)
    page = await r.text()
    assert 'method="post" action="/panel/logout"' in page
    assert 'href="/panel/logout"' not in page

    # 自定义平台 ID：点号/保留字/大写均拒绝且不落库
    for bad in ("..", ".", "new", "accounts", "Apps", "bad id!"):
        r = await client.post(
            "/panel/platforms/accounts/create",
            data={"platform": "__custom__", "new_platform_id": bad,
                  "new_platform_display": "X", "display_name": "y"},
            headers=headers, allow_redirects=False)
        assert r.status == 200
        assert "新软件 ID 非法" in await r.text()
    platform_ids = {p.platform_id for p in services.account_repo.list_platforms()}
    assert platform_ids.isdisjoint({"..", ".", "new", "accounts", "Apps", "bad id!"})

    r = await client.post(
        "/panel/platforms/accounts/create",
        data={"platform": "__custom__", "new_platform_id": "telegram",
              "new_platform_display": "Telegram", "display_name": "电报"},
        headers=headers, allow_redirects=False)
    assert r.status == 302
    assert r.headers["Location"].startswith("/panel/platforms/telegram/accounts/acc_")


async def test_account_config_page_redacts_mcp_servers(platform_bundle):
    client = platform_bundle["client"]
    services = platform_bundle["services"]
    headers = _auth(platform_bundle)
    account = _seed_account(services, "qq", "主号", 1)
    secret = "sk-mcp-SUPER-SECRET-TOKEN-123"
    servers = [{
        "name": "internal", "url": "https://example.org/mcp", "enabled": True,
        "auth": {"type": "bearer", "token": secret},
    }]
    services.config_store.set(SCOPE_GLOBAL, "", "MCP_SERVERS", servers, actor="test")

    r = await client.get(f"/panel/platforms/qq/accounts/{account.account_id}/config",
                         headers=headers)
    body = await r.text()
    assert r.status == 200
    assert secret not in body
    assert "redacted" in body

    # 留空提交保持原值（不清空 MCP_SERVERS）
    revision = services.config_store.get_revision(SCOPE_ACCOUNT, account.account_id, "MCP_SERVERS")
    r = await client.post(
        f"/panel/platforms/qq/accounts/{account.account_id}/config/save",
        data={"key": "MCP_SERVERS", "value": "", "revision": str(revision)},
        headers=headers, allow_redirects=False)
    assert r.status == 302
    assert "保持原配置不变" in unquote(r.headers["Location"])
    stored = services.config_store.get(SCOPE_GLOBAL, "", "MCP_SERVERS")
    assert secret in json.dumps(stored, ensure_ascii=False)


# ---------- audit4_security S2：MCP WebUI 测试/保存 SSRF ----------


async def test_mcp_webui_blocks_loopback_and_redirects(tmp_path):
    server, repo = _make_web_server(
        tmp_path / "base", WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="secret123")
    try:
        assert server._mcp_server_error(
            "x", "http://127.0.0.1:1234/mcp", "") != ""
        assert server._mcp_server_error(
            "x", "http://169.254.169.254/latest/meta-data", "") != ""
        assert server._mcp_server_error("x", "https://example.org/mcp", "") == ""
        async with TestClient(TestServer(server.build_app())) as client:
            headers = {"Authorization": "Bearer " + server._issue_token()}
            r = await client.post(
                "/panel/mcp/edit",
                data={"mcp_action": "add", "mcp_index": "", "mcp_name": "internal",
                      "mcp_url": "http://127.0.0.1:1234/mcp", "mcp_enabled": "1"},
                headers=headers, allow_redirects=False)
            assert r.status == 302 and "err=1" in r.headers["Location"]
            assert server._read_mcp_servers() == []
    finally:
        repo.close()

    hits = {"source": 0, "target": 0}

    async def source(request):
        hits["source"] += 1
        return web.json_response({"result": {"serverInfo": {"name": "internal", "version": "1"}}})

    async def redirect(request):
        hits["source"] += 1
        raise web.HTTPFound(f"http://127.0.0.1:{target_server.port}/pong")

    async def target(request):
        hits["target"] += 1
        return web.Response(text="pong")

    src_app = web.Application()
    src_app.router.add_post("/mcp", source)
    src_app.router.add_post("/redir", redirect)
    tgt_app = web.Application()
    tgt_app.router.add_post("/pong", target)
    async with TestServer(tgt_app) as target_server:
        async with TestServer(src_app) as source_server:
            base_srv, base_repo = _make_web_server(
                tmp_path / "ping_base", MCP_ALLOWED_HOSTS=[])
            try:
                ok, _msg = await base_srv._mcp_ping(
                    f"http://127.0.0.1:{source_server.port}/mcp", 5)
                assert ok is False
            finally:
                base_repo.close()
            allow_srv, allow_repo = _make_web_server(
                tmp_path / "ping_allow", MCP_ALLOWED_HOSTS=["127.0.0.1"])
            try:
                assert allow_srv._mcp_server_error(
                    "x", "http://127.0.0.1:1234/mcp", "",
                    allow_srv._mcp_allowed_hosts()) == ""
                ok, msg = await allow_srv._mcp_ping(
                    f"http://127.0.0.1:{source_server.port}/mcp", 5)
                assert ok is True, msg
                ok, msg = await allow_srv._mcp_ping(
                    f"http://127.0.0.1:{source_server.port}/redir", 5)
                assert ok is False and "重定向" in msg
            finally:
                allow_repo.close()
    assert hits["source"] == 2
    assert hits["target"] == 0


# ---------- audit4_webui F6 + webui3 #3：离线包暂存清理与坏清单收敛 ----------


@pytest.fixture
async def apps_bundle(tmp_path):
    from tests.test_webui_apps import APP_ID, make_app, staging_token, zip_app

    engine = DeploymentEngine(str(tmp_path / "apps"))
    db = str(tmp_path / "config_store.db")
    from src.services.webui_render.platform_services import PlatformServices
    services = PlatformServices(
        account_repo=AccountRepository(db),
        config_store=ConfigStore(db),
        credential_service=CredentialService(db),
    )
    cfg = _settings()
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(cfg, repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(cfg, config_service, data_dir=str(tmp_path / "webui"))
    app = server.build_app()
    app[PLATFORM_SERVICES_KEY] = services
    app[APP_DEPLOY_ENGINE_KEY] = engine
    services.account_repo.upsert_platform(PlatformRecord(
        platform_id="qq", display_name="QQ", icon="🐧", kind="onebot", built_in=True))
    token = server._issue_token()
    async with TestClient(TestServer(app)) as client:
        yield {"client": client, "engine": engine, "token": token,
               "tmp": tmp_path, "APP_ID": APP_ID, "make_app": make_app,
               "zip_app": zip_app, "staging_token": staging_token}
    repo.close()
    engine.close()


def _bad_manifest_zip(data_version="abc"):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("flowerie.app.json", json.dumps({
            "format": 1, "id": "demo", "version": "1.0.0",
            "data_version": data_version,
            "components": {"c": {"version": "1.0.0"}},
        }))
        archive.writestr("c/manifest.json", json.dumps({
            "api_version": "1", "id": "c", "version": "1.0.0", "permissions": []}))
        archive.writestr("c/services.json", json.dumps({"provides": []}))
        archive.writestr("c/main.py", "#")
    return buf.getvalue()


async def test_app_staging_cleanup_after_confirm_and_stale_ttl(apps_bundle):
    client = apps_bundle["client"]
    engine = apps_bundle["engine"]
    tmp = apps_bundle["tmp"]
    app_id = apps_bundle["APP_ID"]
    headers = {"Authorization": "Bearer " + apps_bundle["token"]}
    make_app, zip_app = apps_bundle["make_app"], apps_bundle["zip_app"]

    v1 = make_app(str(tmp / "src" / "v1"))
    plan = engine.build_plan(v1)
    candidate = engine.prepare_switch(plan)
    engine.activate(plan, candidate)

    v2 = make_app(str(tmp / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"})
    form = FormData()
    form.add_field("package", zip_app(v2), filename="v2.zip",
                   content_type="application/zip")
    r = await client.post("/panel/apps/install", data=form, headers=headers,
                          allow_redirects=False)
    assert r.status == 302
    token = apps_bundle["staging_token"](r)
    uploads = tmp / "apps" / "app_uploads"
    assert (uploads / token).is_dir()

    # 未勾选确认：不执行切换也不删除暂存（可重试）
    r = await client.post(f"/panel/apps/{app_id}/upgrade/confirm",
                          data={"staging": token}, headers=headers,
                          allow_redirects=False)
    assert r.status == 200 and "请勾选" in await r.text()
    assert (uploads / token).is_dir()

    # 确认切换成功后清理暂存目录
    r = await client.post(f"/panel/apps/{app_id}/upgrade/confirm",
                          data={"staging": token, "confirm": "1"}, headers=headers,
                          allow_redirects=False)
    assert r.status == 302
    assert engine.load_active(app_id).revision == 2
    assert not list(uploads.glob("*"))

    # TTL 清理：超期目录在列表页访问时清理
    old_token = "0123456789abcdef"
    old_dir = uploads / old_token
    old_dir.mkdir(parents=True, exist_ok=True)
    os.utime(old_dir, (0, 0))
    r = await client.get("/panel/apps", headers=headers)
    assert r.status == 200
    assert not old_dir.exists()


async def test_app_bad_manifest_and_staging_preview_return_readable_error(apps_bundle):
    client = apps_bundle["client"]
    tmp = apps_bundle["tmp"]
    app_id = apps_bundle["APP_ID"]
    headers = {"Authorization": "Bearer " + apps_bundle["token"]}
    uploads = tmp / "apps" / "app_uploads"

    form = FormData()
    form.add_field("package", _bad_manifest_zip(), filename="bad.zip",
                   content_type="application/zip")
    r = await client.post("/panel/apps/install", data=form, headers=headers)
    assert r.status == 200
    body = await r.text()
    assert "无法生成升级计划" in body
    assert not uploads.exists() or not list(uploads.glob("*"))

    # GET upgrade 预览遇到坏清单同样返回可读错误并清理暂存
    staged = "abcdef0123456789"
    staging_dir = uploads / staged
    with zipfile.ZipFile(BytesIO(_bad_manifest_zip())) as archive:
        archive.extractall(staging_dir)
    r = await client.get(f"/panel/apps/{app_id}/upgrade?staging={staged}",
                         headers=headers)
    assert r.status == 200
    body = await r.text()
    assert "离线包内容不合法" in body or "无法生成升级计划" in body
    assert not staging_dir.exists()


# ---------- audit4_security S4：x_panel 侧不跨账号比较相似草稿 ----------


def test_x_panel_similarity_is_account_scoped():
    from src.services.webui_render.x_panel import View

    target_draft = {
        "key": "d2", "parts": ["same text"], "state": "editing",
        "target": "", "fact": "", "media": "", "due": 0, "title": "t",
        "index": 0, "generation": 1, "rev": 1, "content_version": 1,
        "changed": 1,
    }
    same_account_other = {
        "key": "d1", "parts": ["same text"], "state": "approved",
        "removed": False,
    }

    class _Db:
        def __init__(self, drafts):
            self.drafts = drafts

        def rows(self, aid, kind, limit):
            if aid == "acc_a" and kind == "draft":
                return list(self.drafts)
            return []

        def get(self, aid, kind, key):
            return None

    class _Studio:
        def __init__(self, db):
            self.db = db

        def now(self):
            return 0

        def identity(self, aid, active=False):
            return {"handle": "a", "profile": "default", "account_id": aid,
                    "generation": 1, "scopes": ["tweet.read"], "active": True,
                    "model": ""}

        def matches(self, aid, draft):
            raise AssertionError("x_panel 不应调用跨账号的 Editor.matches")

    class _Req:
        headers = {"Authorization": "Bearer tok"}
        cookies = {}
        query = {}

    db = _Db([same_account_other, target_draft])
    view = View(_Req(), _Studio(db), aid="acc_a", tab="edit")
    assert view.similar_draft(target_draft) is True
    html = view.detail(target_draft)
    assert "similar" in html or "相似" in html
    # 另一个账号（即使 db 能返回其草稿）不得被 x_panel 比较
    db_other = _Db([same_account_other])
    view_other = View(_Req(), _Studio(db_other), aid="acc_b", tab="edit")
    other_draft = dict(target_draft, key="d3")
    assert view_other.similar_draft(other_draft) is False
