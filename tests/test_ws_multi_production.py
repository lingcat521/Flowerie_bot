"""B5a 反向 WS 多账号生产装配验收测试（计划书 §三 B5；b0d §5.3 八项先决条件）。

做法：**进程内 ReferenceGateway**（tests/fixtures/reference_gateway，[FIXTURE] 证据
等级）扮反向 WS 网关，经 ``AccountRuntimeAssembler`` + ``WSMultiProductionService``
装配后验收：

- **双账号回环**：两个 reverse_ws 账号（OB11 QQ / OB12 飞书）各自经
  MultiAccountWSServer 收发——入站事件 → B2 落库 → 插件总线 → AccountRouter
  业务/路由处理 → 出站回执到达网关（B3 结构化收据）；
- **单所有者不冲突**：默认 QQ（BOT_QQ）保持存量 ``ws_server`` 路径，存量服务与
  多账号服务并存、端口互异、事件只被一条链路处理（无重复消费）；
- **bind token**：无 token / 错 token 的连接被拒（1008）、正确 token 路由到对应
  账号、轮换后旧 token 失效；无凭据服务时降级（token 绑定关闭）；
- **unbound 连接**：身份反查不中时事件只缓冲不投递，``stats()/status()`` 可见；
- **生命周期**：shutdown 干净（无残留监听）；
- **回归门禁**：不注入生产装配时维持既有 ``skipped_reverse_ws`` 语义。

全程 loopback，不联网、不需要真机；真机验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""

import asyncio
import socket
import time
from types import SimpleNamespace

import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from src.core.account_scope import AccountRouter
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED_REVERSE_WS,
    STATUS_FAILED,
    STATUS_SKIPPED_REVERSE_WS,
    AccountRuntimeAssembler,
    router_event_handler,
)
from src.runtime.business_event_ingress import BusinessEventDispatcher
from src.runtime.ws_multi_production import (
    WS_BIND_TOKEN_PARAM,
    WSMultiProductionService,
)
from src.transport.universal_connections import UniversalConnectionManager
from src.transport.ws_server import WebSocketServer
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_account_assembly import _seed, _Stores

_QQ_SELF = {"platform": "qq", "user_id": "100200300"}
_FEISHU_SELF = {"platform": "feishu", "user_id": "90001"}


@pytest.fixture
def stores(tmp_path):
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


# ------------------------------------------------------------------ 夹具


class _CountingAiCall:
    """假 AI 调用：计数 + 固定回复（断言「router 是否被调用」）。"""

    def __init__(self, reply: str = "stub-reply") -> None:
        self.reply = reply
        self.calls = 0

    async def __call__(self, user_message: str, context_text: str, scope) -> str:
        self.calls += 1
        return self.reply


class _FakePluginManager:
    """假插件管理器：记录插件总线投递（B2 层补齐的 dispatch_event）。"""

    def __init__(self) -> None:
        self.calls: list = []

    async def dispatch_event(self, event_type: str, payload: dict) -> list:
        self.calls.append((event_type, payload))
        return []


class _StubLegacyRouter:
    """存量 ws_server 的路由替身：记录事件，验证「事件只被一条链路处理」。"""

    def __init__(self) -> None:
        self.events: list = []
        self.global_state = SimpleNamespace(ws_connected=False)
        self.process_semaphore = asyncio.Semaphore(1)

    async def process_event(self, data: dict) -> None:
        self.events.append(data)


async def _make_dispatcher(tmp_path, ai=None):
    """B2 契约层分发器（toggle=关 → 交还原路由 AccountRouter，走完整业务链路）。"""
    repo = BusinessRepository(str(tmp_path / "business.db"))
    router = AccountRouter()
    counting_ai = ai if ai is not None else _CountingAiCall()
    plugins = _FakePluginManager()
    dispatcher = BusinessEventDispatcher(
        repo=repo,
        router=router,
        toggle=lambda _aid: False,
        fallback=router_event_handler(router, counting_ai),
        plugin_manager=plugins,
    )
    return dispatcher, repo, counting_ai, plugins


_CREDENTIALS_UNSET = object()  # 哨兵：区分「未传」（用 stores.creds）与「显式 None」（降级）


async def _make_world(
    stores,
    *,
    on_event_out,
    default_qq_bot_id=None,
    port=0,
    credential_service=_CREDENTIALS_UNSET,
):
    """装配一个反向 WS 多账号世界：生产服务 + 装配器（注入生产装配分支）。"""
    service = WSMultiProductionService(
        stores.repo,
        stores.config,
        credential_service=(stores.creds if credential_service is _CREDENTIALS_UNSET else credential_service),
        on_event_out=on_event_out,
        default_qq_bot_id=default_qq_bot_id,
        port=port,
    )
    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(
        stores.repo,
        stores.config,
        stores.creds,
        manager,
        router=AccountRouter(),
        on_event_out=on_event_out,
        reverse_ws_production=service,
    )
    runtimes = await assembler.assemble_all()
    return service, assembler, runtimes


def _seed_reverse(stores, *, platform_id, account_id, connection_id, protocol, self_identity, params=None):
    _seed(
        stores,
        platform_id=platform_id,
        account_id=account_id,
        connection_id=connection_id,
        transport="reverse_ws",
        protocol=protocol,
        self_identity=self_identity,
        params=params or {},
    )


def _grab_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_for(predicate, timeout=10.0, what="条件"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    return None


async def _wait_until(predicate, timeout=10.0, what="条件"):
    result = await _wait_for(predicate, timeout=timeout, what=what)
    assert result, "等待 %s 超时" % what
    return result


async def _stop(service):
    await service.shutdown()
    task = service.run_task
    if task is not None and not task.done():
        await asyncio.wait_for(task, timeout=10.0)


# ------------------------------------------------------------------ 双账号回环


async def test_dual_reverse_ws_accounts_full_loop(stores, tmp_path):
    """[FIXTURE] 两个 reverse_ws 账号经 MultiAccountWSServer 完成完整业务回环。

    OB11 QQ 走 self 身份反查绑定；OB12 飞书走 query token 绑定（覆盖两条路由）。
    """
    dispatcher, repo, ai, plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot11",
        self_identity=_QQ_SELF,
    )
    _seed_reverse(
        stores,
        platform_id="feishu",
        account_id="acc_feishu_rev",
        connection_id="conn_feishu_rev",
        protocol="onebot12",
        self_identity=_FEISHU_SELF,
    )
    service, _assembler, runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    try:
        by_account = {r.account_id: r for r in runtimes}
        assert by_account["acc_qq_rev"].status == STATUS_ASSEMBLED_REVERSE_WS
        assert by_account["acc_feishu_rev"].status == STATUS_ASSEMBLED_REVERSE_WS
        # 装配产物持有服务端引用（用于出站，b0d §5.3-2）
        assert by_account["acc_qq_rev"].reverse_ws_server is service.server
        # bind token 已生成：ref 落 connection_params（界面只见 ref，b0d §5.3-3）
        assert stores.config.list_connection_params("conn_feishu_rev")[WS_BIND_TOKEN_PARAM]
        token_feishu = service.tokens.current_token("acc_feishu_rev")
        assert token_feishu

        port = await service.start()
        assert port, "多账号服务未启动监听"
        url = "ws://127.0.0.1:%s/" % port
        gw_qq = ReferenceGateway(protocol="onebot11", self_identity=_QQ_SELF, event_id_mode="none")
        gw_feishu = ReferenceGateway(protocol="onebot12", self_identity=_FEISHU_SELF)
        await gw_qq.connect_reverse(url)  # OB11：self 反查
        await gw_feishu.connect_reverse(url + "?account=acc_feishu_rev&token=" + token_feishu)

        # 各推一条 @bot 群消息（召唤判定 → AccountRouter → AI → 原账号出站）
        await gw_qq.push_event(
            gw_qq.make_message_event(
                detail_type="group",
                group_id=556677,
                user_id=999111,
                message_id=7001,
                message_segments=[
                    {"type": "at", "data": {"qq": "100200300"}},
                    {"type": "text", "data": {"text": " 你好呀"}},
                ],
            )
        )
        await gw_feishu.push_event(
            gw_feishu.make_message_event(
                detail_type="group",
                group_id="feishu-grp-1",
                user_id="user-42",
                message_segments=[
                    {"type": "mention", "data": {"user_id": "90001"}},
                    {"type": "text", "data": {"text": " hi"}},
                ],
            )
        )

        # 出站回执到达各自网关（OB11 send_group_msg / OB12 send_message）
        sent_qq = await _wait_until(lambda: gw_qq.sent_messages[:1], what="QQ 回复到达网关")
        assert sent_qq[0]["action"] == "send_group_msg"
        assert sent_qq[0]["group_id"] == "556677"
        assert sent_qq[0]["message"] == "stub-reply"
        sent_feishu = await _wait_until(lambda: gw_feishu.sent_messages[:1], what="飞书回复到达网关")
        assert sent_feishu[0]["action"] == "send_message"
        assert sent_feishu[0]["group_id"] == "feishu-grp-1"
        assert ai.calls == 2  # 两个账号各自一次（双账号隔离）

        # B2 落库：两账号各有会话 + 入站消息（§二.2 收件先落库）
        session_qq = await _wait_until(
            lambda: repo.get_session(SessionKey("acc_qq_rev", "group", "556677")), what="QQ 业务会话落库"
        )
        assert session_qq.account_id == "acc_qq_rev"
        msg_qq = await _wait_until(
            lambda: repo.get_message_by_upstream(SessionKey("acc_qq_rev", "group", "556677"), "7001", "message"),
            what="QQ 入站消息落库",
        )
        assert msg_qq.direction == "inbound"
        session_feishu = await _wait_until(
            lambda: repo.get_session(SessionKey("acc_feishu_rev", "group", "feishu-grp-1")), what="飞书业务会话落库"
        )
        assert session_feishu.account_id == "acc_feishu_rev"

        # 插件总线投递（B2 层补齐：3.0 路径事件进插件订阅）
        assert len(plugins.calls) == 2
        assert {event_type for event_type, _payload in plugins.calls} == {"message"}

        # B3 结构化收据链路（AccountScopeSender → 多账号服务 → 网关回执）
        receipt = await by_account["acc_qq_rev"].sender.send_group_receipt(
            SessionKey("acc_qq_rev", "group", "556677"), "回执测试"
        )
        assert receipt.state == "accepted"
        assert receipt.message_id
        assert gw_qq.sent_messages[-1]["message"] == "回执测试"

        # 状态可查（b0d §5.3-1/7/8）
        status = service.status()
        assert status["port"] == port
        assert set(status["bound_accounts"]) == {"acc_qq_rev", "acc_feishu_rev"}
        assert {a["account_id"] for a in status["accounts"]} == {"acc_qq_rev", "acc_feishu_rev"}
        assert all(a["online"] for a in status["accounts"])
    finally:
        await _stop(service)
        repo.close()


# ------------------------------------------------------------------ 单所有者不冲突


async def test_default_qq_stays_single_owner_and_services_coexist(stores, tmp_path):
    """[FIXTURE] 默认 QQ 保持存量 ws_server；两服务并存、端口互异、无重复消费。"""
    dispatcher, repo, ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_default_qq",
        connection_id="conn_default_qq",
        protocol="onebot11",
        self_identity=_QQ_SELF,
    )
    _seed_reverse(
        stores,
        platform_id="wechat",
        account_id="acc_wechat_rev",
        connection_id="conn_wechat_rev",
        protocol="onebot12",
        self_identity={"platform": "wechat", "user_id": "wx_001"},
    )
    service, _assembler, runtimes = await _make_world(
        stores, on_event_out=dispatcher.dispatch, default_qq_bot_id="100200300"
    )

    legacy_port = _grab_free_port()
    legacy_config = SimpleNamespace(WS_HOST="127.0.0.1", WS_PORT=legacy_port, WS_TOKEN="", EVENT_PROCESS_TIMEOUT=10)
    legacy_router = _StubLegacyRouter()
    legacy = WebSocketServer(legacy_config, legacy_router)
    legacy_task = asyncio.create_task(legacy.run())
    try:
        by_account = {r.account_id: r for r in runtimes}
        # 默认 QQ 交还存量路径（单一所有者）；微信账号走多账号服务
        assert by_account["acc_default_qq"].status == STATUS_SKIPPED_REVERSE_WS
        assert by_account["acc_wechat_rev"].status == STATUS_ASSEMBLED_REVERSE_WS
        assert service.get("acc_default_qq") is None

        port = await service.start()
        assert port, "多账号服务未启动监听"
        await _wait_until(lambda: legacy._server is not None, what="存量服务监听")
        # 两个服务共存：端口互不相同，都在监听
        assert port != legacy_port

        # 存量链路：NapCat 网关连 WS_PORT（默认 QQ 单一所有者）
        gw_legacy = ReferenceGateway(protocol="onebot11", self_identity=_QQ_SELF)
        await gw_legacy.connect_reverse("ws://127.0.0.1:%s/" % legacy_port)
        await gw_legacy.push_event(
            gw_legacy.make_message_event(
                detail_type="group",
                group_id=111,
                user_id=222,
                message_id=9001,
                message_segments=[{"type": "text", "data": {"text": "legacy"}}],
            )
        )
        # 多账号链路：微信网关经 token 绑定
        gw_wechat = ReferenceGateway(protocol="onebot12", self_identity={"platform": "wechat", "user_id": "wx_001"})
        token = service.tokens.current_token("acc_wechat_rev")
        await gw_wechat.connect_reverse("ws://127.0.0.1:%s/?account=acc_wechat_rev&token=%s" % (port, token))
        await gw_wechat.push_event(
            gw_wechat.make_message_event(
                detail_type="group",
                group_id="wx-grp",
                user_id="wx-user",
                message_segments=[
                    {"type": "mention", "data": {"user_id": "wx_001"}},
                    {"type": "text", "data": {"text": " hi"}},
                ],
            )
        )

        # 事件只被一条链路处理：存量事件只进 stub 路由
        await _wait_until(lambda: len(legacy_router.events) == 1, what="存量事件进存量路由")
        assert legacy_router.events[0].get("post_type") == "message"
        # 多账号事件只走 B2 → AccountRouter（AI 各一次），且微信账号拿到回复
        await _wait_until(lambda: ai.calls == 1, what="多账号事件进 AccountRouter")
        sent = await _wait_until(lambda: gw_wechat.sent_messages[:1], what="微信回复到达网关")
        assert sent[0]["group_id"] == "wx-grp"
        # 无重复消费：默认 QQ 事件没有进 B2（会话不存在）、存量链路也没有 AI 回复
        assert repo.get_session(SessionKey("acc_default_qq", "group", "111")) is None
        assert gw_legacy.sent_messages == []
        assert len(legacy_router.events) == 1
    finally:
        await legacy.shutdown()
        await asyncio.wait_for(legacy_task, timeout=10.0)
        await _stop(service)
        repo.close()


# ------------------------------------------------------------------ bind token


async def test_bind_token_rejection_routing_and_rotation(stores, tmp_path):
    """[FIXTURE] 无 token 拒绝（1008）/ 错 token 拒绝 / 正确 token 路由 / 轮换后旧 token 失效。"""
    dispatcher, repo, _ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, _runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    try:
        port = await service.start()
        assert port, "多账号服务未启动监听"
        url = "ws://127.0.0.1:%s/" % port

        # 无 token：拒绝 1008（b0d §5.3-3 / 传输层既有语义）
        async with websockets.connect(url + "?account=acc_qq_rev", open_timeout=5) as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.recv()
            assert exc_info.value.rcvd.code == 1008
        # 错 token：拒绝 1008
        async with websockets.connect(url + "?account=acc_qq_rev&token=bad", open_timeout=5) as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.recv()
            assert exc_info.value.rcvd.code == 1008

        # 正确 token：连接路由到对应账号（事件落该账号的库）
        token = service.tokens.current_token("acc_qq_rev")
        gw = ReferenceGateway(protocol="onebot12", self_identity=_QQ_SELF)
        assert await gw.connect_reverse(url + "?account=acc_qq_rev&token=" + token)
        await gw.push_event(
            gw.make_message_event(
                detail_type="group",
                group_id="g-token",
                user_id="u-token",
                message_segments=[{"type": "text", "data": {"text": "token 绑定"}}],
            )
        )
        await _wait_until(
            lambda: repo.get_session(SessionKey("acc_qq_rev", "group", "g-token")), what="token 绑定事件落库"
        )
        assert service.server.bound_accounts() == ["acc_qq_rev"]

        # 轮换：旧 token 失效
        new_token = service.tokens.rotate_token("acc_qq_rev", "conn_qq_rev")
        assert new_token != token
        async with websockets.connect(url + "?account=acc_qq_rev&token=" + token, open_timeout=5) as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.recv()
            assert exc_info.value.rcvd.code == 1008
        # 新 token 可连
        gw2 = ReferenceGateway(protocol="onebot12", self_identity=_QQ_SELF)
        assert await gw2.connect_reverse(url + "?account=acc_qq_rev&token=" + new_token)
        await _wait_until(lambda: service.server.connection_count >= 1, what="新 token 连接就绪")
        await gw2.disconnect_reverse()
    finally:
        await _stop(service)
        repo.close()


async def test_service_without_credentials_degrades_token_binding(stores, tmp_path):
    """[CODE/FIXTURE] 无凭据服务 → resolver=None：携带 account/token 的连接被拒（既有降级语义）。"""
    dispatcher, _repo, _ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch, credential_service=None)
    try:
        assert runtimes[0].status == STATUS_ASSEMBLED_REVERSE_WS  # self 身份绑定仍可用
        assert service.tokens.enabled is False
        port = await service.start()
        assert port, "多账号服务未启动监听"
        url = "ws://127.0.0.1:%s/" % port
        async with websockets.connect(url + "?account=acc_qq_rev&token=anything", open_timeout=5) as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.recv()
            assert exc_info.value.rcvd.code == 1008
        # 无 query 的连接仍按 self 身份反查正常绑定
        gw = ReferenceGateway(protocol="onebot12", self_identity=_QQ_SELF)
        assert await gw.connect_reverse(url)
        await gw.push_event(
            gw.make_message_event(
                detail_type="group",
                group_id="g-degrade",
                user_id="u-degrade",
                message_segments=[{"type": "text", "data": {"text": "降级路径"}}],
            )
        )
        await _wait_until(lambda: "acc_qq_rev" in service.server.bound_accounts(), what="self 身份反查绑定")
        status = service.status()
        assert "acc_qq_rev" in status["bound_accounts"]
    finally:
        await _stop(service)
        _repo.close()


# ------------------------------------------------------------------ unbound 连接


async def test_unbound_connection_buffers_not_delivered(stores, tmp_path):
    """[FIXTURE] self 反查不中：事件只缓冲不投递，stats()/status() 可见（b0d §5.3-8）。"""
    dispatcher, repo, ai, plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, _runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    try:
        port = await service.start()
        assert port, "多账号服务未启动监听"
        gw = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "999999999"})
        assert await gw.connect_reverse("ws://127.0.0.1:%s/" % port)
        await gw.push_event(
            gw.make_message_event(
                detail_type="group",
                group_id="g-unbound",
                user_id="u-unbound",
                message_segments=[{"type": "text", "data": {"text": "无绑定"}}],
            )
        )
        await _wait_until(lambda: service.stats()["buffered_events"] == 1, what="事件入缓冲")

        assert service.unbound_connection_count == 1
        assert repo.get_session(SessionKey("acc_qq_rev", "group", "g-unbound")) is None
        assert ai.calls == 0 and plugins.calls == []  # 不投递 = 不落库不路由不进插件
        status = service.status()
        assert status["unbound_connections"] == 1
        assert status["buffered_events"] == 1
        assert status["bound_accounts"] == []
    finally:
        await _stop(service)
        repo.close()


# ------------------------------------------------------------------ 出站失败路径


async def test_outbound_to_offline_account_returns_failed_receipt(stores, tmp_path):
    """[CODE/FIXTURE] 账号未绑定在线连接：出站 receipt 为 failed（结构化错误不抛）。"""
    dispatcher, _repo, _ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    try:
        runtime = runtimes[0]
        assert runtime.sender is not None
        receipt = await runtime.sender.send_group_receipt(SessionKey("acc_qq_rev", "group", "g-1"), "离线测试")
        assert receipt.state == "failed"
        assert receipt.as_bool() is False  # 旧 bool 表面层同样失败
        # 直接经服务端出站：结构化错误不抛
        result = await service.server.send_action("acc_qq_rev", "send_group_msg", {})
        assert result["ok"] is False
        assert result["error"] == "account_not_bound"
    finally:
        await _stop(service)
        _repo.close()


# ------------------------------------------------------------------ 生命周期


async def test_shutdown_releases_everything(stores, tmp_path):
    """[FIXTURE] shutdown 干净：无残留连接、无残留监听、run 任务结束。"""
    dispatcher, _repo, _ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, _runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    port = await service.start()
    assert port, "多账号服务未启动监听"
    url = "ws://127.0.0.1:%s/" % port
    gw = ReferenceGateway(protocol="onebot12", self_identity=_QQ_SELF)
    token = service.tokens.current_token("acc_qq_rev")
    assert await gw.connect_reverse(url + "?account=acc_qq_rev&token=" + token)
    await _wait_until(lambda: service.server.connection_count == 1, what="连接就绪")

    await _stop(service)
    assert service.server.connection_count == 0
    assert service.server.bound_accounts() == []
    assert service.server.actual_port is None  # 端口已释放
    # 网关侧写事件失败（连接已被服务端关闭，不再投递）
    assert (
        await gw.push_event(
            gw.make_message_event(detail_type="group", message_segments=[{"type": "text", "data": {"text": "停机后"}}])
        )
        is False
    )
    # 端口不再监听：新连接被拒绝
    with pytest.raises(OSError):
        async with websockets.connect(url, open_timeout=3):
            pass
    await gw.stop()


# ------------------------------------------------------------------ 回归门禁


async def test_reverse_ws_still_skipped_without_production(stores, tmp_path):
    """[CODE] 不注入生产装配 → 维持既有 skipped_reverse_ws 语义（不改既有行为）。"""
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_rev",
        connection_id="conn_rev",
        protocol="onebot11",
        self_identity=_QQ_SELF,
    )
    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(stores.repo, stores.config, stores.creds, manager)
    runtimes = await assembler.assemble_all()
    assert len(runtimes) == 1
    assert runtimes[0].status == STATUS_SKIPPED_REVERSE_WS
    assert manager.list_registered() == []  # 无 UniversalConnection


async def test_bad_protocol_reverse_ws_fails_isolated(stores, tmp_path):
    """[CODE] 协议非法的 reverse_ws 账号标 failed，不阻塞其他账号（隔离不变式）。"""
    dispatcher, _repo, _ai, _plugins = await _make_dispatcher(tmp_path)
    _seed_reverse(
        stores,
        platform_id="x",
        account_id="acc_bad_protocol",
        connection_id="conn_bad_protocol",
        protocol="x_api",
        self_identity={"platform": "x", "user_id": "x-1"},
    )
    _seed_reverse(
        stores,
        platform_id="qq",
        account_id="acc_qq_rev",
        connection_id="conn_qq_rev",
        protocol="onebot12",
        self_identity=_QQ_SELF,
    )
    service, _assembler, runtimes = await _make_world(stores, on_event_out=dispatcher.dispatch)
    try:
        by_account = {r.account_id: r for r in runtimes}
        assert by_account["acc_bad_protocol"].status == STATUS_FAILED
        assert by_account["acc_qq_rev"].status == STATUS_ASSEMBLED_REVERSE_WS
        assert len(service.runtimes) == 1  # 只有合法账号进了多账号服务
    finally:
        await _stop(service)
        _repo.close()
