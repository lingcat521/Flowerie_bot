"""平台化工作区（3.0 阶段四 wave 3）路由与页面测试。

契约源：docs/3.0/design.md §0/§7/§9 与 3.0.0.txt §4（按软件重排）。

覆盖：
- 会话鉴权拦截（GET 与 POST 都核对）
- 总览首页 / 软件首页 / 账号工作区子页（真实三库数据，无数据如实显示）
- 账号选择器（多候选显示选择器；单候选直接重定向）
- 连接向导提交流程 → 身份模型落库（连接 + 绑定 + 连接参数 + token 走凭据库）
- 配置覆盖页：五级继承显示 + 来源标注 + 提交到账号作用域 + 409 冲突语义
- 旧入口重定向（LEGACY_ROUTE_MAP 落成真实路由）
- 诊断在线测试（注入桩服务器；forward_ws 如实标注暂不支持）

全部本机构造数据（内存 / 临时 SQLite），无真机、无真网络。[FIXTURE]
"""
import sqlite3

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.config_store.credentials import CredentialService
from src.config_store.schema import SCOPE_ACCOUNT, SCOPE_GLOBAL, SCOPE_PLATFORM
from src.config_store.store import ConfigStore
from src.identity.models import (
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
)
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer
from src.services.webui_render.platform_nav import LEGACY_ROUTE_MAP
from src.services.webui_render.platform_router import LEGACY_REDIRECT_KEYS
from src.services.webui_render.platform_services import PlatformServices
from src.transport.webui_lifecycle import PLATFORM_SERVICES_KEY

NOW = 1_700_000_000.0


class FakeWsServer:
    """MultiAccountWSServer 探测/测试桩：actual_port 表示在监听。"""

    def __init__(self, port=58080, action_result=None):
        self._host = "127.0.0.1"
        self.actual_port = port
        self.calls = []
        self._action_result = action_result or {
            "ok": True, "data": {"user_id": "10001", "nickname": "花璃"},
        }

    async def send_action(self, account_id, action, params=None, timeout=None):
        self.calls.append((account_id, action, params, timeout))
        return self._action_result


@pytest.fixture
def platform(tmp_path):
    """三库（账号库 / 配置库 / 凭据服务）+ 注入到 WebUI app 的 PlatformServices。"""
    db = str(tmp_path / "config_store.db")
    services = PlatformServices(
        account_repo=AccountRepository(db),
        config_store=ConfigStore(db),
        credential_service=CredentialService(db),
    )
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-platform-key")
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(config, repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(config, config_service, data_dir=str(tmp_path / "webui"))
    app = server.build_app()
    app[PLATFORM_SERVICES_KEY] = services
    token = server._issue_token()
    try:
        yield {
            "services": services, "server": server, "app": app,
            "token": token, "db": db, "tmp": tmp_path,
        }
    finally:
        repo.close()


class _ClientBundle(dict):
    """同时暴露 TestClient 方法（get/post）与注入数据的字典（services/app/token）。"""

    def __init__(self, http_client, base):
        super().__init__(base)
        object.__setattr__(self, "_http", http_client)

    def __getattr__(self, name):
        return getattr(self._http, name)

    def get(self, *args, **kwargs):
        return self._http.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return self._http.post(*args, **kwargs)


@pytest.fixture
async def client(platform):
    async with TestClient(TestServer(platform["app"])) as c:
        yield _ClientBundle(c, platform)


def auth(platform) -> dict:
    return {"Authorization": "Bearer " + platform["token"]}


def seed_qq(platform, *, accounts=("主号",)):
    repo = platform["services"].account_repo
    repo.upsert_platform(PlatformRecord(
        platform_id="qq", display_name="QQ", icon="🐧", kind="onebot", built_in=True))
    created = []
    for i, name in enumerate(accounts):
        record = AccountRecord(
            account_id=f"acc_{i:08x}", platform_id="qq", display_name=name,
            account_type="", status="active", note="", created_at=NOW, updated_at=NOW)
        repo.upsert(record)
        created.append(record)
    return created


# --- 会话鉴权拦截（GET 与 POST 都核对） ---


async def test_unauthenticated_get_redirects_to_login(client):
    response = await client.get("/panel/overview", allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "/panel"


async def test_unauthenticated_post_redirects_to_login(client):
    response = await client.post("/panel/platforms/accounts/create",
                                 data={"platform": "qq", "display_name": "x"},
                                 allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "/panel"


async def test_unknown_platform_home_is_404(client):
    response = await client.get("/panel/platforms/qq", headers=auth(client))
    assert response.status == 404


async def test_unknown_account_is_404(client):
    seed_qq(client)
    response = await client.get("/panel/platforms/qq/accounts/acc_deadbeef/overview",
                                headers=auth(client))
    assert response.status == 404


async def test_account_of_other_platform_is_404(client):
    repo = client["services"].account_repo
    repo.upsert_platform(PlatformRecord(
        platform_id="wechat", display_name="微信", icon="💬", kind="onebot", built_in=True))
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/wechat/accounts/{account.account_id}/overview", headers=auth(client))
    assert response.status == 404


# --- 总览首页 ---


async def test_overview_home_lists_platforms_and_accounts(client):
    seed_qq(client, accounts=("主号", "小号"))
    response = await client.get("/panel/overview", headers=auth(client))
    assert response.status == 200
    body = await response.text()
    assert "QQ" in body and "主号" in body and "小号" in body
    assert "暂无待处理事件" in body
    assert "暂无需要人工处理的问题" in body
    assert "添加账号" in body  # 「添加账号」始终可见


async def test_overview_home_empty_is_honest(client):
    response = await client.get("/panel/overview", headers=auth(client))
    body = await response.text()
    assert "尚未添加任何软件" in body


async def test_overview_home_shows_real_problems(client):
    repo = client["services"].account_repo
    seed_qq(client)
    repo.upsert(AccountRecord(
        account_id="acc_unclaimed", platform_id="qq", display_name="待认领号",
        status="unclaimed", created_at=NOW, updated_at=NOW))
    response = await client.get("/panel/overview", headers=auth(client))
    body = await response.text()
    assert "待认领" in body


# --- 软件首页与账号工作区 ---


async def test_platform_home_lists_accounts(client):
    seed_qq(client, accounts=("主号",))
    response = await client.get("/panel/platforms/qq", headers=auth(client))
    assert response.status == 200
    body = await response.text()
    assert "主号" in body and "进入工作区" in body


async def test_account_root_redirects_to_overview(client):
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}", headers=auth(client),
        allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].endswith("/overview")


async def test_account_overview_shows_real_status_and_no_fake_data(client):
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/overview", headers=auth(client))
    body = await response.text()
    assert "当前状态" in body and "离线" in body  # 无连接 → 离线（真实推导）
    assert "暂无失败收发记录" in body
    assert "[TODO]" not in body  # 会话正文已接线


async def test_account_chats_reports_missing_business_services(client):
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/chats", headers=auth(client))
    body = await response.text()
    assert "[TODO]" not in body
    assert "业务收件流尚未装配" in body


async def test_account_status_aggregates_from_connection_records(client):
    repo = client["services"].account_repo
    account = seed_qq(client)[0]
    repo.upsert_connection(ConnectionRecord(
        connection_id="conn_00000001", transport="reverse_ws", protocol="onebot11",
        impl_hint="napcat", label="测试", status="online", created_at=NOW, updated_at=NOW))
    from src.identity.models import AccountBinding
    repo.upsert_binding(AccountBinding(
        binding_id="bind_00000001", account_id=account.account_id,
        connection_id="conn_00000001", role="both", self_identity={"platform": "qq", "user_id": "10001"}))
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/overview", headers=auth(client))
    body = await response.text()
    assert "在线" in body
    # 连接页展示网关上报身份（概览页只聚合状态）
    body = await (await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/connections",
        headers=auth(client))).text()
    assert "user_id=10001" in body


# --- 账号选择器 ---


async def test_selector_shown_when_multiple_candidates(client):
    accounts = seed_qq(client, accounts=("主号", "小号"))
    response = await client.get("/panel/platforms/qq/accounts?page=chats",
                                headers=auth(client), allow_redirects=False)
    assert response.status == 200
    body = await response.text()
    assert "选择账号" in body and "主号" in body and "小号" in body
    assert f"/panel/platforms/qq/accounts/{accounts[0].account_id}/chats" in body


async def test_selector_redirects_when_single_candidate(client):
    account = seed_qq(client)[0]
    response = await client.get("/panel/platforms/qq/accounts?page=chats",
                                headers=auth(client), allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].endswith(f"/accounts/{account.account_id}/chats")


# --- 连接向导 ---


async def test_wizard_step1_disables_reverse_ws_when_server_absent(client):
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/connections/new", headers=auth(client))
    body = await response.text()
    assert 'value="reverse_ws"' in body and "disabled" in body
    assert "服务端未运行" in body


async def test_wizard_full_flow_forward_ws_persists_identity_and_credential(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    headers = auth(client)

    # 第一步：选实现 + 选传输
    response = await client.post(f"{base}/connections/new",
                                 data={"protocol": "onebot11", "transport": "forward_ws",
                                       "impl_hint": "napcat"},
                                 headers=headers, allow_redirects=False)
    assert response.status == 302
    assert "transport=forward_ws" in response.headers["Location"]

    # 第二步：填写接入参数并提交
    response = await client.post(f"{base}/connections/create",
                                 data={"protocol": "onebot11", "transport": "forward_ws",
                                       "impl_hint": "napcat", "label": "公司网关",
                                       "gateway_url": "ws://127.0.0.1:3001/onebot/v11",
                                       "token": "secret-token-abcdef"},
                                 headers=headers, allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].startswith(f"{base}/connections")

    # 身份模型落库核对
    repo = client["services"].account_repo
    bindings = repo.list_bindings(account.account_id)
    assert len(bindings) == 1
    connection = repo.get_connection(bindings[0].connection_id)
    assert connection.transport == "forward_ws"
    assert connection.protocol == "onebot11"
    assert connection.impl_hint == "napcat"
    assert connection.label == "公司网关"

    store = client["services"].config_store
    params = store.list_connection_params(connection.connection_id)
    assert params["gateway_url"] == "ws://127.0.0.1:3001/onebot/v11"
    ref_id = params["auth_ref"]
    assert ref_id.startswith("cref_")

    # token 明文不得落表：连接参数表中只能有引用 ref_id
    raw = sqlite3.connect(client["db"]).execute(
        "SELECT value FROM connection_params").fetchall()
    assert not any("secret-token-abcdef" in (row[0] or "") for row in raw)
    assert client["services"].credential_service.resolve(ref_id) == "secret-token-abcdef"
    status = client["services"].credential_service.status(ref_id)
    assert status["status"] == "configured"

    # 连接页如实显示（不渲染令牌明文）
    body = await (await client.get(f"{base}/connections", headers=headers)).text()
    assert "公司网关" in body and "forward_ws" in body
    assert "secret-token-abcdef" not in body


async def test_wizard_reverse_ws_blocked_when_server_not_running(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    response = await client.post(f"{base}/connections/create",
                                 data={"protocol": "onebot12", "transport": "reverse_ws",
                                       "token": "tok"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 200
    body = await response.text()
    assert "反向 WS 多连接服务端未运行" in body
    assert client["services"].account_repo.list_bindings(account.account_id) == []


async def test_wizard_reverse_ws_with_running_server(client):
    account = seed_qq(client)[0]
    client["services"].reverse_ws_server = FakeWsServer(port=58081)
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    response = await client.post(f"{base}/connections/create",
                                 data={"protocol": "onebot12", "transport": "reverse_ws",
                                       "label": "反向", "token": "reverse-token"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 302
    repo = client["services"].account_repo
    binding = repo.list_bindings(account.account_id)[0]
    connection = repo.get_connection(binding.connection_id)
    assert connection.transport == "reverse_ws"
    params = client["services"].config_store.list_connection_params(connection.connection_id)
    assert params["ws_host"] == "127.0.0.1"
    assert params["ws_port"] == "58081"
    body = await (await client.get(f"{base}/connections/new?protocol=onebot12&transport=reverse_ws",
                                   headers=auth(client))).text()
    assert "ws://127.0.0.1:58081" in body  # 步骤二生成连接专用接入信息


async def test_wizard_validates_forward_ws_url(client):
    account = seed_qq(client)[0]
    response = await client.post(
        f"/panel/platforms/qq/accounts/{account.account_id}/connections/create",
        data={"protocol": "onebot11", "transport": "forward_ws", "gateway_url": "not-a-url"},
        headers=auth(client), allow_redirects=False)
    assert response.status == 200
    assert "ws:// 或 wss://" in await response.text()


async def test_add_account_flow_creates_platform_and_account(client):
    response = await client.post("/panel/platforms/accounts/create",
                                 data={"platform": "__custom__", "new_platform_id": "telegram",
                                       "new_platform_display": "Telegram",
                                       "display_name": "电报喵"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 302
    location = response.headers["Location"]
    assert location.startswith("/panel/platforms/telegram/accounts/acc_")
    assert location.endswith("/connections/new")
    repo = client["services"].account_repo
    platform = next((p for p in repo.list_platforms() if p.platform_id == "telegram"), None)
    assert platform is not None and platform.built_in is False
    accounts = repo.list("telegram")
    assert len(accounts) == 1 and accounts[0].display_name == "电报喵"


async def test_add_account_rejects_invalid_platform_id(client):
    response = await client.post("/panel/platforms/accounts/create",
                                 data={"platform": "__custom__", "new_platform_id": "bad id!",
                                       "new_platform_display": "X", "display_name": "y"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 200
    assert "新软件 ID 非法" in await response.text()


async def test_add_account_rejects_duplicate_display_name(client):
    seed_qq(client)
    response = await client.post("/panel/platforms/accounts/create",
                                 data={"platform": "qq", "display_name": "主号"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 200
    assert "已存在" in await response.text()


# --- 配置覆盖页：五级继承 + 来源标注 + 提交 + 409 ---


async def test_config_page_shows_inheritance_levels_and_sources(client):
    account = seed_qq(client)[0]
    store = client["services"].config_store
    store.set(SCOPE_GLOBAL, "", "BOT_COOLDOWN", "9", actor="test")
    store.set(SCOPE_PLATFORM, "qq", "BOT_COOLDOWN", "7", actor="test")
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/config", headers=auth(client))
    body = await response.text()
    assert "BOT_COOLDOWN" in body
    assert "account:" in body  # 来源标注（scope_label）
    assert "生效" in body and "被覆盖" in body
    assert "全局默认" in body


async def test_config_save_writes_to_account_scope(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    response = await client.post(f"{base}/config/save",
                                 data={"key": "BOT_COOLDOWN", "value": "3", "revision": "0"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 302
    store = client["services"].config_store
    assert store.get(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN") == 3
    # 回显页面带来源标注
    body = await (await client.get(response.headers["Location"], headers=auth(client))).text()
    assert "已保存到账号作用域" in body


async def test_config_save_bool_checkbox(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    response = await client.post(f"{base}/config/save",
                                 data={"key": "AI_ENABLED", "value_true": "true",
                                       "revision": "0"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 302
    store = client["services"].config_store
    assert store.get(SCOPE_ACCOUNT, account.account_id, "AI_ENABLED") is True


async def test_config_save_conflict_is_409(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    store = client["services"].config_store
    store.set(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN", "5", actor="other")
    response = await client.post(f"{base}/config/save",
                                 data={"key": "BOT_COOLDOWN", "value": "3", "revision": "0"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 409
    body = await response.text()
    assert "已被他人修改" in body
    # 当前值仍是 5
    assert store.get(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN") == 5


async def test_config_delete_falls_back_to_inheritance(client):
    account = seed_qq(client)[0]
    base = f"/panel/platforms/qq/accounts/{account.account_id}"
    store = client["services"].config_store
    store.set(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN", "3", actor="test")
    revision = store.get_revision(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN")
    response = await client.post(f"{base}/config/delete",
                                 data={"key": "BOT_COOLDOWN", "revision": str(revision)},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 302
    assert store.get(SCOPE_ACCOUNT, account.account_id, "BOT_COOLDOWN") is None


async def test_config_page_marks_env_managed_read_only(client):
    account = seed_qq(client)[0]
    response = await client.get(
        f"/panel/platforms/qq/accounts/{account.account_id}/config", headers=auth(client))
    body = await response.text()
    assert "由启动环境管理" in body
    assert "FLOWERIE_DATA_DIR" in body


# --- 旧入口重定向 ---


async def test_legacy_redirects_registered(client):
    assert len(LEGACY_REDIRECT_KEYS) == len(LEGACY_ROUTE_MAP) - 1  # nicknames 让位于既有页面
    for key, target in LEGACY_ROUTE_MAP.items():
        response = await client.get(f"/panel/{key}", headers=auth(client), allow_redirects=False)
        if key == "nicknames":
            # /panel/nicknames 是既有 GET 页面路由（不覆盖）——只验证未被新路由劫持
            assert response.status in (200, 302)
            continue
        assert response.status == 302, key
        assert response.headers["Location"] == target


async def test_legacy_knowledge_redirect_points_to_qq_selector(client):
    response = await client.get("/panel/knowledge", headers=auth(client), allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].startswith("/panel/platforms/qq/accounts")


async def test_legacy_target_system_pages_resolve(client):
    response = await client.get("/panel/system/config", headers=auth(client))
    assert response.status == 200
    assert "配置管理" in await response.text()
    response = await client.get("/panel/apps", headers=auth(client))
    assert response.status == 200
    assert "插件应用" in await response.text()


# --- 诊断 ---


async def test_diagnostics_test_with_stub_reverse_ws_server(client):
    account = seed_qq(client)[0]
    repo = client["services"].account_repo
    from src.identity.models import AccountBinding
    repo.upsert_connection(ConnectionRecord(
        connection_id="conn_00000002", transport="reverse_ws", protocol="onebot11",
        impl_hint="", label="反向", status="online", created_at=NOW, updated_at=NOW))
    repo.upsert_binding(AccountBinding(
        binding_id="bind_00000002", account_id=account.account_id,
        connection_id="conn_00000002", role="both", self_identity={}))
    fake = FakeWsServer(port=58082)
    client["services"].reverse_ws_server = fake
    response = await client.post(
        f"/panel/platforms/qq/accounts/{account.account_id}/diagnostics/test",
        headers=auth(client), allow_redirects=False)
    assert response.status == 200
    body = await response.text()
    assert "探测成功" in body and "10001" in body
    assert fake.calls and fake.calls[0][0] == account.account_id
    assert fake.calls[0][1] == "get_login_info"  # 只读探测


async def test_diagnostics_test_reports_failure_honestly(client):
    account = seed_qq(client)[0]
    from src.identity.models import AccountBinding
    repo = client["services"].account_repo
    repo.upsert_connection(ConnectionRecord(
        connection_id="conn_00000003", transport="reverse_ws", protocol="onebot11",
        label="反向", status="online", created_at=NOW, updated_at=NOW))
    repo.upsert_binding(AccountBinding(
        binding_id="bind_00000003", account_id=account.account_id,
        connection_id="conn_00000003", role="both", self_identity={}))
    client["services"].reverse_ws_server = FakeWsServer(
        port=58083, action_result={"ok": False, "error": "account_not_bound"})
    response = await client.post(
        f"/panel/platforms/qq/accounts/{account.account_id}/diagnostics/test",
        headers=auth(client), allow_redirects=False)
    body = await response.text()
    assert "探测失败" in body and "account_not_bound" in body


async def test_diagnostics_forward_ws_reports_not_supported_honestly(client):
    account = seed_qq(client)[0]
    from src.identity.models import AccountBinding
    repo = client["services"].account_repo
    repo.upsert_connection(ConnectionRecord(
        connection_id="conn_00000004", transport="forward_ws", protocol="onebot11",
        label="正向", status="online", created_at=NOW, updated_at=NOW))
    repo.upsert_binding(AccountBinding(
        binding_id="bind_00000004", account_id=account.account_id,
        connection_id="conn_00000004", role="both", self_identity={}))
    response = await client.post(
        f"/panel/platforms/qq/accounts/{account.account_id}/diagnostics/test",
        headers=auth(client), allow_redirects=False)
    body = await response.text()
    assert "属阶段二装配" in body


# --- 零 JS 基线：页面不含 <script> ---


async def test_platform_pages_contain_no_script(client):
    seed_qq(client, accounts=("主号", "小号"))
    headers = auth(client)
    urls = [
        "/panel/overview", "/panel/apps", "/panel/system",
        "/panel/platforms/qq",
        "/panel/platforms/qq/accounts?page=chats",
        "/panel/platforms/qq/accounts/acc_00000000/overview",
        "/panel/platforms/qq/accounts/acc_00000000/chats",
        "/panel/platforms/qq/accounts/acc_00000000/connections",
        "/panel/platforms/qq/accounts/acc_00000000/connections/new",
        "/panel/platforms/qq/accounts/acc_00000000/diagnostics",
        "/panel/platforms/qq/accounts/acc_00000000/config",
        "/panel/platforms/new",
    ]
    for url in urls:
        body = await (await client.get(url, headers=headers)).text()
        assert "<script" not in body, url


@pytest.mark.parametrize("theme", ["default", "dark", "sakura", "ocean", "amoled"])
async def test_workspaces_share_legacy_background_and_glass_preferences(client, theme):
    server = client["server"]
    repo = server.config_service.repository
    for key, value in {"theme": theme, "bg_color__" + theme: "#182436",
                       "panel_opacity": "68", "panel_style": "glass"}.items():
        repo.set_pref(key, value)
    # A real image exercises the same adaptive composition as legacy pages.
    server._background_composition = lambda: ("/panel/background?v=123", 1.5)
    seed_qq(client)
    baseline = server._panel_appearance()
    for path in ("/panel/overview", "/panel/platforms/qq", "/panel/apps",
                 "/panel/platforms/qq/accounts/acc_00000000/diagnostics"):
        response = await client.get(path, headers=auth(client))
        assert response.status == 200
        body = await response.text()
        assert f'class="theme-{theme} pglass"' in body
        assert baseline["bg_rules"] in body
        assert f'--panel-bg:{baseline["panel_bg_css"]}' in body
        assert 'class="heading-art"' in body and 'class="heading-icon"' in body
        assert '<script' not in body


@pytest.mark.parametrize(("suffix", "eyebrow"), [
    ("overview", "Account Overview"), ("chats", "Conversation Desk"),
    ("connections", "Connection Center"), ("connections/new", "Connection Wizard"),
    ("diagnostics", "Connection Diagnostics"), ("config", "Account Configuration"),
])
async def test_account_pages_have_independent_heading_and_mobile_context(client, suffix, eyebrow):
    seed_qq(client)
    response = await client.get(f"/panel/platforms/qq/accounts/acc_00000000/{suffix}", headers=auth(client))
    assert response.status == 200
    body = await response.text()
    assert f'class="page-eyebrow">{eyebrow}</p>' in body
    assert "当前：平台工作区" not in body
    assert 'name="panel-nav-group" open' in body
