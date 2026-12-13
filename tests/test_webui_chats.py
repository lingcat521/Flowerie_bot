
"""B3-UI 账号会话页验收测试（计划书 §三 卡 B3 UI 半边 + §4.3 账号会话页）。

做法：**进程内 ReferenceGateway**（tests/fixtures/reference_gateway，[FIXTURE] 证据等级）
扮 OB11 forward_ws 网关，经 ``AccountRuntimeAssembler`` 装配真实 AccountRuntime；
Web UI 用真实 ``WebUIServer.build_app()`` + TestClient，业务服务（B1 收件存储 /
B3 发件出站 / 装配运行时）按组合根同一形式注入 ``app[BUSINESS_SERVICES_KEY]``。

必须证明（卡片目标逐条）：
- **回环**：页面表单提交 → 模拟网关收到 send_group_msg → 刷新页面读到回执
  （accepted + 上游消息 ID，资源键文案）；
- **双击**：同一表单（同一 operation_key 隐藏域）提交两次 → 一份记录、一次出站，
  页面显示「已提交过，未重发」（不是发送失败）；
- **跨账号改 URL**：A 账号会话 URL 换 B 账号 ID / 无效会话键 → 404；
- **写后超时与重启**：async 响应 → 页面「上游已受理，待核对」；新仓储对象读
  同一 db 记录仍在，待核对页列出且可凭证据补记；
- 空态、未登录 302、非法 session_key、回执三态、资源键（含 Accept-Language 切换）。

全程 loopback，不联网、不需要真机；真机验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""

import html as _html
import re
from dataclasses import dataclass
from urllib.parse import quote

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.core.account_scope import AccountRouter
from src.identity.models import AccountRecord, PlatformRecord
from src.identity.session import SessionKey
from src.repositories.account_repository import AccountRepository
from src.repositories.business_repository import BusinessOperationRecord, BusinessRepository
from src.repositories.settings_repository import SettingsRepository
from src.runtime.account_assembly import AccountRuntimeAssembler
from src.runtime.business_outbox import BusinessOutbox
from src.services.config_service import ConfigService
from src.services.i18n import build_context
from src.services.web_ui import WebUIServer
from src.services.webui_render.platform_services import BusinessServices, PlatformServices
from src.transport.universal_connections import UniversalConnectionManager
from src.transport.webui_lifecycle import BUSINESS_SERVICES_KEY, PLATFORM_SERVICES_KEY
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_account_assembly import _seed, _start_with_gateways, _Stores
from tests.test_business_outbox import _ScriptedGateway

ACCOUNT_ID = "acc_00000001"
OTHER_ACCOUNT_ID = "acc_00000002"
SELF_USER_ID = "100200300"
NOW = 1_700_000_000.0

#: 与 chats_panel.SESSIONS_PAGE_SIZE 一致（列表分页测试的边界）
SESSIONS_PAGE = 20


def _chats_url(account_id: str = ACCOUNT_ID) -> str:
    return f"/panel/platforms/qq/accounts/{account_id}/chats"


def _pending_url(account_id: str = ACCOUNT_ID) -> str:
    return f"{_chats_url(account_id)}/pending"


def _detail_url(composite: str, account_id: str = ACCOUNT_ID) -> str:
    return f"{_chats_url(account_id)}/{quote(composite, safe='')}"


def _seed_key(*, conversation_type: str = "group", external_id: str = "556677") -> SessionKey:
    return SessionKey(ACCOUNT_ID, conversation_type, external_id)


@dataclass
class _World:
    stores: _Stores
    gateway: ReferenceGateway
    repo: BusinessRepository
    outbox: BusinessOutbox
    assembler: AccountRuntimeAssembler
    business_db: str


async def _make_world(tmp_path, *, send_receipt: str = "ok", wired: bool = True) -> _World:
    """单账号 OB11 世界：脚本网关（回执三态）+ 装配运行时 + B1/B3 收件出站。"""
    stores = _Stores(tmp_path)
    gateway = _ScriptedGateway(
        protocol="onebot11",
        impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": SELF_USER_ID},
        event_id_mode="none",
        send_receipt=send_receipt,
    )
    await gateway.start()
    _seed(
        stores,
        platform_id="qq",
        account_id=ACCOUNT_ID,
        connection_id="conn_demo",
        transport="forward_ws",
        protocol="onebot11",
        self_identity={"platform": "qq", "user_id": SELF_USER_ID},
        params={"url": "ws://127.0.0.1:%d" % gateway.actual_port, "auth_ref": stores.auth_ref},
    )
    business_db = str(tmp_path / "business.db")
    repo = BusinessRepository(business_db)
    outbox = BusinessOutbox(repo)
    assembler = AccountRuntimeAssembler(
        stores.repo, stores.config, stores.creds, UniversalConnectionManager(), router=AccountRouter(), probe=False
    )
    await assembler.assemble_all()
    await _start_with_gateways(assembler, [assembler.get(ACCOUNT_ID)])
    assert await gateway.wait_for_client(), "ReferenceGateway 未等到 WS 客户端连入"
    return _World(stores, gateway, repo, outbox, assembler, business_db)


def _seed_message(
    world: _World,
    key: SessionKey,
    *,
    text: str,
    direction: str = "inbound",
    upstream: str = "7001",
    when: float = NOW,
    state: str = "open",
) -> None:
    """种子一条「会话 + 消息」（收件流落库后的形态；不经分发器，避免 AI 自动回答）。"""
    world.repo.upsert_session(key, business_state=state, last_active_at=when)
    world.repo.record_message(
        key,
        direction=direction,
        source="onebot",
        upstream_message_id=upstream,
        event_kind="message",
        content_type="text",
        text=text,
        created_at=when,
    )


class _Bundle:
    """HTTP 客户端 + 注入句柄 + 鉴权头的测试束。"""

    def __init__(
        self, http: TestClient, token: str, world: _World, app, account_repo, settings_repo: SettingsRepository
    ):
        self.http = http
        self.token = token
        self.world = world
        self.app = app
        self.account_repo = account_repo
        self.settings_repo = settings_repo

    def auth(self, extra=None):
        headers = {"Authorization": "Bearer " + self.token}
        if extra:
            headers.update(extra)
        return headers

    async def get(self, path, **kwargs):
        headers = kwargs.pop("headers", None)
        return await self.http.get(path, headers=self.auth(headers), **kwargs)

    async def post(self, path, data=None, **kwargs):
        headers = kwargs.pop("headers", None)
        return await self.http.post(path, headers=self.auth(headers), data=data, **kwargs)


async def _make_bundle(tmp_path, *, send_receipt: str = "ok", wired: bool = True) -> _Bundle:
    """真实 WebUIServer + 已装配账号 + 注入业务服务（组合根同一形式）。"""
    world = await _make_world(tmp_path, send_receipt=send_receipt)
    config = Settings(_env_file=None, BOT_QQ=int(SELF_USER_ID), DEEPSEEK_API_KEY="test-chats-key")
    settings_repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(config, settings_repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(config, config_service, data_dir=str(tmp_path / "webui"))
    app = server.build_app()
    ps = PlatformServices(
        account_repo=AccountRepository(str(tmp_path / "ps.db")),
        config_store=ConfigStore(str(tmp_path / "ps.db")),
        credential_service=CredentialService(str(tmp_path / "ps.db")),
    )
    ps.account_repo.upsert_platform(
        PlatformRecord(platform_id="qq", display_name="QQ", icon="🐧", kind="onebot", built_in=True)
    )
    for account_id, display in ((ACCOUNT_ID, "主号"), (OTHER_ACCOUNT_ID, "副号")):
        ps.account_repo.upsert(
            AccountRecord(
                account_id=account_id,
                platform_id="qq",
                display_name=display,
                account_type="",
                status="active",
                note="",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    app[PLATFORM_SERVICES_KEY] = ps
    if wired:
        app[BUSINESS_SERVICES_KEY] = BusinessServices(
            repository=world.repo, outbox=world.outbox, runtime_resolver=world.assembler.get
        )
    token = server._issue_token()
    http = TestClient(TestServer(app))
    await http.start_server()
    return _Bundle(http, token, world, app, ps.account_repo, settings_repo)


async def _close_bundle(bundle: _Bundle) -> None:
    await bundle.world.assembler.stop_all()
    await bundle.world.gateway.stop()
    bundle.world.repo.close()
    bundle.world.stores.close()
    bundle.settings_repo.close()
    await bundle.http.close()


@pytest.fixture
async def chats(tmp_path, request):
    bundle = await _make_bundle(tmp_path, wired=getattr(request, "param", True))
    try:
        yield bundle
    finally:
        await _close_bundle(bundle)


# --- 表单解析（从详情页 HTML 取 action + 隐藏域，模拟浏览器提交行为） ---


_REPLY_FORM_RE = re.compile(r'<form method="post" action="(?P<action>[^"]*?/reply)"(?P<body>.*?)</form>', re.S)


def _parse_reply_form(body_text: str):
    form = _REPLY_FORM_RE.search(body_text)
    assert form, "详情页未找到回复表单"
    body = form.group("body")

    def field(name: str) -> str:
        match = re.search(r'name="%s" value="([^"]*)"' % name, body)
        return _html.unescape(match.group(1)) if match else ""

    return _html.unescape(form.group("action")), {
        "operation_key": field("operation_key"),
        "draft_version": field("draft_version"),
        "target": field("target"),
    }


async def _submit_reply(bundle: _Bundle, detail_body: str, *, text: str):
    """从详情页取回复表单 → 提交（默认跟随重定向回详情看回执）。"""
    action, hidden = _parse_reply_form(detail_body)
    return await bundle.post(action, data={"text": text, **hidden})


# --------------------------------------------------------------- 会话列表


async def test_session_list_shows_real_sessions_and_previews(chats):
    """[FIXTURE] 会话列表接真实查询：会话卡 + 状态徽标 + 最近消息预览。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="你好呀，花璃", state="open")
    key_private = _seed_key(conversation_type="private", external_id="999111")
    _seed_message(chats.world, key_private, text="私聊消息", state="taken", upstream="7002", when=NOW + 60)

    response = await chats.get(_chats_url())
    assert response.status == 200
    body = await response.text()
    # 会话卡含外部 ID（原义不进资源）与资源键文案
    assert "556677" in body and "999111" in body
    assert "群聊" in body and "私聊" in body  # type_group / type_private
    assert "待处理" in body and "人工处理中" in body  # state_open / state_taken
    assert "你好呀，花璃" in body  # 最近消息预览
    assert "暂无消息" not in body
    # 待核对入口存在（当前 0 条）
    assert "待核对（0）" in body
    # W2 挂载点标注不在列表页（只在详情页）；列表页不含接管按钮
    assert "接管" not in body


async def test_session_list_empty_state_is_honest(chats):
    """[FIXTURE] 无会话：如实渲染资源键空态，不造假数据。"""
    response = await chats.get(_chats_url())
    assert response.status == 200
    body = await response.text()
    assert "本账号还没有会话" in body
    assert "556677" not in body


async def test_session_list_pagination_cursor(chats):
    """[FIXTURE] 分页游标：>PageSize 条会话出「下一页」，第二页不重不漏。"""
    for index in range(SESSIONS_PAGE + 2):
        _seed_message(
            chats.world,
            _seed_key(external_id="g%d" % index),
            text="消息 %d" % index,
            upstream="7%03d" % index,
            when=NOW + index,
        )
    response = await chats.get(_chats_url())
    body = await response.text()
    assert "下一页" in body
    next_link = re.search(r'href="([^"]*?before_ts=[^"]*?)"', body)
    assert next_link, "缺少分页游标链接"
    page2 = await chats.get(next_link.group(1).replace("&amp;", "&"))
    body2 = await page2.text()
    assert page2.status == 200
    # 倒序分页：第一页含最新 g21/g20；第二页是剩下的最早两条
    assert "g0" in body2 and "g1" in body2
    assert "g21" not in body2


async def test_session_list_uses_resource_keys_per_locale(chats):
    """[FIXTURE] 资源键断言：zh-CN 默认 / en-US 经 Accept-Language 切换。"""
    _seed_message(chats.world, _seed_key(), text="你好呀")
    zh = await chats.get(_chats_url())
    assert "群聊" in await zh.text()
    en = await chats.get(_chats_url(), headers={"Accept-Language": "en-US"})
    body = await en.text()
    assert "Group chat" in body
    assert "Last activity" in body


# --------------------------------------------------------------- 会话详情


async def test_detail_shows_messages_and_reply_form(chats):
    """[FIXTURE] 详情：消息流（方向徽标）+ 回复表单（幂等键隐藏域）。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="第一句", upstream="7001", when=NOW)
    _seed_message(chats.world, key, text="第二句", upstream="7002", when=NOW + 30)
    response = await chats.get(_detail_url(key.composite()))
    assert response.status == 200
    body = await response.text()
    assert "第一句" in body and "第二句" in body
    assert "收入" in body  # dir_inbound
    action, hidden = _parse_reply_form(body)
    assert action.endswith("/reply")
    assert hidden["operation_key"].startswith("chatreply_")
    assert hidden["target"] == "7002"  # 回复对象=最近带上游 ID 的入站消息
    assert "[W2 待实现]" not in body
    assert f'/panel/platforms/qq/accounts/{ACCOUNT_ID}/business?room={quote(key.composite(), safe="")}' in body
    assert "QQ 群问答" in body


async def test_detail_invalid_session_key_is_404(chats):
    """[FIXTURE] 非法 session_key（格式不符）→ 404。"""
    response = await chats.get(f"{_chats_url()}/not-a-session-key", allow_redirects=False)
    assert response.status == 404


async def test_detail_cross_account_url_is_404(chats):
    """[FIXTURE] 跨账号改 URL：A 账号会话键挂到 B 账号 URL → 404（§二.1 账号归属）。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="A 账号会话")
    cross = _detail_url(key.composite(), account_id=OTHER_ACCOUNT_ID)
    assert (await chats.get(cross)).status == 404
    # 不存在的账号同样 404
    unknown = _detail_url(key.composite(), account_id="acc_deadbeef")
    assert (await chats.get(unknown)).status == 404


async def test_detail_unknown_session_is_404(chats):
    """[FIXTURE] 合法键但会话不存在（DB 内无记录）→ 404。"""
    key = SessionKey(ACCOUNT_ID, "group", "000000")
    assert (await chats.get(_detail_url(key.composite()))).status == 404


@pytest.mark.parametrize("chats", [False], indirect=True)
async def test_detail_not_wired_falls_back_honestly(chats):
    """[FIXTURE] 详情页在未注入业务服务时同样渲染诚实空态（不 500）。"""
    response = await chats.get(_detail_url(_seed_key().composite()))
    assert response.status == 200
    assert "业务收件流尚未装配" in await response.text()


# --------------------------------------------------------------- 回复回环（必须证明·一）


async def test_reply_roundtrip_accepted_with_upstream_id(chats):
    """[FIXTURE] 必须证明·回环：页面表单提交 → 网关收到 → 刷新读到回执。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="你好呀", upstream="7001")

    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    response = await chats.post(action, data={"text": "收到，这是人工回复", **hidden})

    assert response.status == 200  # 跟随 303 重定向回详情
    page = await response.text()
    assert "已发送：上游已接受（上游消息 ID：1000001）" in page

    sent = chats.world.gateway.sent_messages
    assert any(
        m["action"] == "send_group_msg" and m["message"] == "收到，这是人工回复" and str(m.get("group_id")) == "556677"
        for m in sent
    )
    operations = chats.world.repo.list_operations_by_account(ACCOUNT_ID)
    assert len(operations) == 1
    assert operations[0].status == "accepted"
    assert operations[0].upstream_message_id == "1000001"
    assert operations[0].session_key == key.composite()
    assert operations[0].target == "7001"  # 被回复的上游消息 id 落库


async def test_reply_receipt_uses_resource_keys_per_locale(chats):
    """[FIXTURE] 回执文案走资源键：en-US 下显示英文回执（不是硬编码字面量）。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="hello", upstream="7001")
    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    response = await chats.post(action, data={"text": "manual reply", **hidden}, headers={"Accept-Language": "en-US"})
    page = await response.text()
    assert "Sent: accepted upstream (upstream message ID: 1000001)" in page


async def test_double_submit_sends_once_and_says_not_resent(chats):
    """[FIXTURE] 必须证明·双击：同一表单提交两次 → 一份记录、一次出站、「未重发」。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="双击测试", upstream="7001")
    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    form_data = {"text": "只发一次", **hidden}

    first = await chats.post(action, data=form_data)
    assert first.status == 200
    assert "已发送：上游已接受" in await first.text()
    second = await chats.post(action, data=form_data)
    assert second.status == 200
    page = await second.text()
    assert "已提交过，未重发" in page
    assert "不是发送失败" in page

    # 网关只收到一条出站；DB 只有一份发件记录
    sends = [m for m in chats.world.gateway.sent_messages if m.get("message") == "只发一次"]
    assert len(sends) == 1
    operations = chats.world.repo.list_operations_by_account(ACCOUNT_ID)
    assert len(operations) == 1
    assert operations[0].status == "accepted"


async def test_reply_empty_text_is_validation_error(chats):
    """[FIXTURE] 空正文：校验错误回显，不出站、不落操作记录。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="空正文测试", upstream="7001")
    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    response = await chats.post(action, data={"text": "   ", **hidden})
    assert response.status == 200
    assert "回复内容不能为空" in await response.text()
    assert not any(m.get("action") == "send_group_msg" for m in chats.world.gateway.sent_messages)
    assert chats.world.repo.list_operations_by_account(ACCOUNT_ID) == []


async def test_failed_receipt_shows_reason(tmp_path):
    """[FIXTURE] 回执 failed：页面显示失败原因（上游错误明细原义透传）。"""
    bundle = await _make_bundle(tmp_path / "failed", send_receipt="failed")
    try:
        key = _seed_key()
        _seed_message(bundle.world, key, text="失败测试", upstream="7001")
        detail = await bundle.get(_detail_url(key.composite()))
        action, hidden = _parse_reply_form(await detail.text())
        response = await bundle.post(action, data={"text": "会失败的回复", **hidden})
        assert response.status == 200
        body = await response.text()
        assert "发送失败：" in body
        assert "retcode=10001" in body  # 上游错误明细（原文，不经资源键）
        operations = bundle.world.repo.list_operations_by_account(ACCOUNT_ID)
        assert len(operations) == 1 and operations[0].status == "failed"
        # 明确失败不重发：再交同一表单 → 未重发
        again = await bundle.post(action, data={"text": "会失败的回复", **hidden})
        assert "已提交过，未重发" in await again.text()
        assert len(bundle.world.gateway.sent_messages) == 1
    finally:
        await _close_bundle(bundle)


# --------------------------------------------------------------- 写后超时与重启（必须证明·二）


async def test_async_receipt_pending_and_survives_restart(tmp_path):
    """[FIXTURE] 必须证明·写后超时与重启：async → 页面「待核对」；新仓储对象记录仍在。"""
    bundle = await _make_bundle(tmp_path / "async", send_receipt="async")
    try:
        key = _seed_key()
        _seed_message(bundle.world, key, text="async 测试", upstream="7001")
        detail = await bundle.get(_detail_url(key.composite()))
        action, hidden = _parse_reply_form(await detail.text())
        response = await bundle.post(action, data={"text": "async 回复", **hidden})
        assert response.status == 200
        page = await response.text()
        assert build_context(locale="zh-CN").tr("inbox.chats.receipt_unknown") in page
        assert "不会自动重发" in page

        # 「重启」：新建仓储对象读同一 db——记录仍在、仍 unknown
        operation = bundle.world.outbox.get(hidden["operation_key"])
        assert operation is not None and operation.status == "unknown"
        reopened = BusinessRepository(bundle.world.business_db)
        try:
            record = reopened.get_operation(hidden["operation_key"])
            assert record is not None and record.status == "unknown"
        finally:
            reopened.close()

        # 待核对页列出该记录（从详情能进）
        pending = await bundle.get(_pending_url())
        pending_body = await pending.text()
        assert pending.status == 200
        assert hidden["operation_key"] in pending_body
        assert key.composite() in pending_body
        # 未盲重发：网关只收到一次（async 帧无 message_id，只记一条出站）
        assert len(bundle.world.gateway.sent_messages) == 1
    finally:
        await _close_bundle(bundle)


async def test_pending_confirm_with_evidence_and_guard(tmp_path):
    """[FIXTURE] 人工补记：凭上游消息 ID 补记为已送达；二次补记被守卫拒绝（不覆盖）。"""
    bundle = await _make_bundle(tmp_path / "confirm", send_receipt="async")
    try:
        key = _seed_key()
        _seed_message(bundle.world, key, text="补记测试", upstream="7001")
        detail = await bundle.get(_detail_url(key.composite()))
        action, hidden = _parse_reply_form(await detail.text())
        await bundle.post(action, data={"text": "待核对回复", **hidden})
        operation_key = hidden["operation_key"]
        assert bundle.world.outbox.get(operation_key).status == "unknown"

        # 缺证据：被拒
        missing = await bundle.post(f"{_pending_url()}/{operation_key}/confirm", data={})
        assert missing.status == 200
        assert "补记为已送达需要填写上游消息 ID 作为证据" in await missing.text()

        confirm = await bundle.post(
            f"{_pending_url()}/{operation_key}/confirm", data={"upstream_message_id": "2000042"}
        )
        assert confirm.status == 200
        assert "已凭远端证据补记为已送达（上游消息 ID：2000042）" in await confirm.text()
        assert bundle.world.outbox.get(operation_key).status == "accepted"
        assert bundle.world.outbox.get(operation_key).upstream_message_id == "2000042"

        # 二次补记被 CAS 守卫拒绝（unknown → accepted 只允许一次）
        again = await bundle.post(f"{_pending_url()}/{operation_key}/confirm", data={"upstream_message_id": "9999"})
        assert again.status == 200
        assert "补记未生效" in await again.text()
        assert bundle.world.outbox.get(operation_key).status == "accepted"
    finally:
        await _close_bundle(bundle)


async def test_pending_mark_failed_with_guard(tmp_path):
    """[FIXTURE] 人工补记失败：unknown → failed（凭排障结论）；已闭环记录不可覆盖。"""
    bundle = await _make_bundle(tmp_path / "markfailed", send_receipt="async")
    try:
        key = _seed_key()
        _seed_message(bundle.world, key, text="失败补记测试", upstream="7001")
        detail = await bundle.get(_detail_url(key.composite()))
        action, hidden = _parse_reply_form(await detail.text())
        await bundle.post(action, data={"text": "待核对回复", **hidden})
        operation_key = hidden["operation_key"]

        mark = await bundle.post(f"{_pending_url()}/{operation_key}/mark-failed", data={"detail": "上游排障确认丢失"})
        assert mark.status == 200
        assert "已补记为失败" in await mark.text()
        assert bundle.world.outbox.get(operation_key).status == "failed"
        assert bundle.world.outbox.get(operation_key).detail == "上游排障确认丢失"

        # 已失败记录不再是待核对态：再次补记被守卫拒绝
        again = await bundle.post(f"{_pending_url()}/{operation_key}/mark-failed", data={})
        assert "补记未生效" in await again.text()
        assert bundle.world.outbox.get(operation_key).status == "failed"

        # 待核对页空态（唯一一条已补记）
        pending = await bundle.get(_pending_url())
        assert pending.status == 200
        assert "暂无待核对的发送记录" in await pending.text()
    finally:
        await _close_bundle(bundle)


async def test_no_runtime_honest_message(chats):
    """[FIXTURE] runtime_resolver 返回 None（连接未装配）：页面提示无法发送，不出站。"""
    key = _seed_key()
    _seed_message(chats.world, key, text="无运行时测试", upstream="7001")
    chats.app[BUSINESS_SERVICES_KEY].runtime_resolver = lambda _aid: None
    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    response = await chats.post(action, data={"text": "发不出去", **hidden})
    assert response.status == 200
    assert "没有装配出站运行时" in await response.text()
    assert not chats.world.gateway.sent_messages


# --------------------------------------------------------------- 未登录（既有鉴权口径）


async def test_unauthenticated_chats_redirects_to_login(chats):
    """[FIXTURE] 未登录 GET / POST 一律 302 → /panel（复用 _require_auth）。"""
    assert (await chats.http.get(_chats_url(), allow_redirects=False)).status == 302
    key = _seed_key()
    _seed_message(chats.world, key, text="鉴权测试", upstream="7001")
    detail = await chats.http.get(_detail_url(key.composite()), allow_redirects=False)
    assert detail.status == 302
    assert detail.headers["Location"] == "/panel"
    reply = await chats.http.post(
        f"{_detail_url(key.composite())}/reply",
        data={"text": "x", "operation_key": "chatreply_abuse", "draft_version": "1"},
        allow_redirects=False,
    )
    assert reply.status == 302
    assert reply.headers["Location"] == "/panel"
    confirm = await chats.http.post(
        f"{_pending_url()}/bizop_x/confirm", data={"upstream_message_id": "1"}, allow_redirects=False
    )
    assert confirm.status == 302
    assert confirm.headers["Location"] == "/panel"


@pytest.mark.parametrize("chats", [False], indirect=True)
async def test_not_wired_shows_honest_empty_state(chats):
    """[FIXTURE] 业务服务未注入：会话页/待核对页如实标注未装配，不假数据。"""
    response = await chats.get(_chats_url())
    assert response.status == 200
    assert "业务收件流尚未装配" in await response.text()
    pending = await chats.get(_pending_url())
    assert pending.status == 200
    assert "业务收件流尚未装配" in await pending.text()


@pytest.mark.parametrize('action,data', [
    ('confirm', {'upstream_message_id': 'foreign-proof'}),
    ('mark-failed', {'detail': 'foreign-change'}),
])
async def test_pending_write_cannot_cross_account_url(chats, action, data):
    from src.repositories.business_repository import BusinessOperationRecord

    key = _seed_key()
    record = BusinessOperationRecord(operation_key='foreign-op',account_id=ACCOUNT_ID,
        session_key=key.composite(),status='unknown')
    assert chats.world.repo.claim_operation(record)
    response = await chats.post(f'{_pending_url(OTHER_ACCOUNT_ID)}/foreign-op/{action}', data=data)
    assert response.status == 200
    assert chats.world.outbox.get('foreign-op').status == 'unknown'


async def test_receipt_query_cannot_forge_sent_result(chats):
    key = _seed_key()
    _seed_message(chats.world, key, text='real message')
    response = await chats.get(_detail_url(key.composite())+'?receipt=accepted&upstream=FORGED&op=nonexistent')
    assert response.status == 200
    body = await response.text()
    assert 'FORGED' not in body
    assert '已发送' not in body


async def test_each_new_reply_form_gets_fresh_operation_key(chats):
    key=_seed_key()
    _seed_message(chats.world,key,text='question',upstream='7001')
    detail=await chats.get(_detail_url(key.composite()))
    action, first=_parse_reply_form(await detail.text())
    response=await chats.post(action,data={'text':'first response',**first})
    action, second=_parse_reply_form(await response.text())
    assert second['operation_key'] != first['operation_key']
    response=await chats.post(action,data={'text':'second response',**second})
    assert response.status == 200
    assert len(chats.world.gateway.sent_messages)==2


async def test_first_submit_without_sender_shows_failure(chats):
    key = _seed_key()
    _seed_message(chats.world, key, text="缺少发送器")
    chats.world.assembler.get(ACCOUNT_ID).sender = None
    detail = await chats.get(_detail_url(key.composite()))
    action, hidden = _parse_reply_form(await detail.text())
    data = {"text": "回复", **hidden}
    response = await chats.post(action, data=data)
    body = await response.text()
    assert "发送失败：" in body
    assert "sender unavailable" in body
    replay = await chats.post(action, data=data)
    assert "已提交过，未重发" in await replay.text()
    assert not chats.world.gateway.sent_messages

@pytest.fixture
def pending_backlog(chats, monkeypatch):
    repo = chats.world.repo
    monkeypatch.setattr(repo, "_clock", lambda: NOW)
    key = _seed_key()
    _seed_message(chats.world, key, text="pending test")
    with repo.transaction() as conn:
        for i in range(101):
            repo.claim_operation(BusinessOperationRecord(f"op{i:03d}", ACCOUNT_ID, key.composite()), conn=conn)
        repo.claim_operation(BusinessOperationRecord("finished", ACCOUNT_ID, key.composite(), status="failed"), conn=conn)
        other = SessionKey(OTHER_ACCOUNT_ID, "group", "556677")
        repo.claim_operation(BusinessOperationRecord("other", OTHER_ACCOUNT_ID, other.composite()), conn=conn)
    return key


async def test_pending_total_above_one_page(chats, pending_backlog):
    for url in (_chats_url(), _detail_url(pending_backlog.composite())):
        response = await chats.get(url)
        assert response.status == 200
        assert "待核对（101）" in await response.text()


async def test_pending_next_page_after_confirmation(chats, pending_backlog):
    response = await chats.get(_pending_url())
    body = await response.text()
    first = re.findall(r"operation_key=<code>([^<]+)</code>", body)
    assert len(first) == 100
    link = re.search(r'href="([^"]+before_ts=[^"]+)"', body)
    assert link is not None
    # Resolve the cursor row between requests. The remaining page still starts after that row.
    await chats.post(f"{_pending_url()}/{first[-1]}/confirm", data={"upstream_message_id": "123"})
    response = await chats.get(_html.unescape(link.group(1)))
    assert response.status == 200
    body = await response.text()
    second = re.findall(r"operation_key=<code>([^<]+)</code>", body)
    assert len(second) == 1
    assert set(first + second) == {f"op{i:03d}" for i in range(101)}
    assert "before_ts=" not in body


def test_chat_timestamp_independent_of_server_timezone(monkeypatch):
    import time

    from src.services.webui_render.chats_panel import _format_time

    if not hasattr(time, "tzset"):
        pytest.skip("requires POSIX TZ switching")
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "JST-9")
            time.tzset()
            ctx = build_context(locale="zh-CN", timezone="Asia/Shanghai")
            assert _format_time(ctx, NOW) == "2023年11月15日 06:13"
    finally:
        time.tzset()
