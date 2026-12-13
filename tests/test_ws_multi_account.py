"""MultiAccountWSServer 验收测试（验收项 2：反向 WS 多账号通用配置通路）。

证据等级标注：
- 传输与事件回环：[FIXTURE]（tests/fixtures/reference_gateway/ReferenceGateway 进程内
  参考网关，本地回环；**不是真机协议端**，真机验收登记在 design.md §8 BLOCKED 项）。
- 仓库/解析器交互：[CODE]（真实 AccountRepository + 真实 OneBot 11/12 解析器）。
"""

import asyncio
import json
import logging

import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from src.adapters.onebot12_parser import OneBot12EventParser
from src.adapters.onebot_parser import OneBotEventParser
from src.identity.models import AccountBinding, AccountRecord
from src.repositories.account_repository import AccountRepository
from src.transport.ws_multi_account import MAX_BUFFERED_EVENTS, MultiAccountWSServer
from tests.fixtures.reference_gateway import ReferenceGateway


class _FakeWS:
    """最小 WS 双端：喂固定帧，`end()` 之后读取结束（模拟客户端断开）。

    与 tests/test_ws_lifecycle.py 的 FakeWS 同路数：只用于断开清理语义这类
    网关腿无法构造的边界（网关会回执每个动作）。
    """

    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []
        self.closed = None
        self._end = asyncio.Event()

    def end(self):
        self._end.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._frames:
            return self._frames.pop(0)
        await self._end.wait()
        raise ConnectionClosed(None, None)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)

    async def wait_closed(self):
        return None

    async def send(self, payload):
        self.sent.append(payload)


# ------------------------------------------------------------------ 装配夹具


def _parser_factory(protocol: str, bot_qq: str):
    """组合根风格的解析器工厂（OB11/OB12 两条协议腿）。"""
    if protocol == "onebot12":
        return OneBot12EventParser(bot_qq=bot_qq or None)
    return OneBotEventParser(bot_qq=bot_qq or None)


def _make_repo(tmp_path, *bindings):
    """建一个含账号+绑定的身份仓库；bindings=(account_id, platform, user_id)。"""
    repo = AccountRepository(str(tmp_path / ("identity-%s.db" % len(bindings))))
    for idx, (account_id, platform, user_id) in enumerate(bindings):
        repo.upsert(
            AccountRecord(
                account_id=account_id,
                platform_id=platform,
                display_name="测试账号-%s" % idx,
                created_at=1.0,
                updated_at=1.0,
            )
        )
        repo.upsert_binding(
            AccountBinding(
                binding_id="bind_%08d" % idx,
                account_id=account_id,
                connection_id="conn_test",
                role="both",
                self_identity={"platform": platform, "user_id": user_id},
            )
        )
    return repo


class EventCollector:
    """on_event 回调：按账号收集事件，供测试等待/断言。"""

    def __init__(self):
        self.events = []  # [(account_id, InternalEvent)]
        self._flag = asyncio.Event()

    async def __call__(self, account_id, ev):
        self.events.append((account_id, ev))
        self._flag.set()

    def by_account(self):
        out = {}
        for account_id, ev in self.events:
            out.setdefault(account_id, []).append(ev)
        return out

    async def wait_for(self, n, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(self.events) < n:
            remaining = deadline - loop.time()
            assert remaining > 0, "等待 %s 条事件超时（仅收到 %s 条）" % (n, len(self.events))
            try:
                await asyncio.wait_for(self._flag.wait(), remaining)
            finally:
                self._flag.clear()


async def _start_server(server):
    """起 run() 任务并等到监听就绪；返回 (task, ws_url)。"""
    task = asyncio.create_task(server.run())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while server.actual_port is None:
        assert loop.time() < deadline, "服务器未在 5s 内就绪"
        await asyncio.sleep(0.01)
    return task, "ws://127.0.0.1:%s/" % server.actual_port


async def _wait_until(predicate, timeout=5.0, what="条件"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "等待 %s 超时" % what
        await asyncio.sleep(0.01)


def _text_event(gateway, text):
    return gateway.make_message_event(
        detail_type="group", group_id="1001", user_id="111", message_segments=[{"type": "text", "data": {"text": text}}]
    )


async def _stop_gateways(*gateways):
    for gw in gateways:
        await gw.stop()


# ------------------------------------------------------------------ 路由：self 身份


async def test_two_accounts_routed_independently(tmp_path):
    """两条 OB12 连接（不同 self_identity）→ 事件各自路由到对应 account_id，互不串。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"), ("acc_bbbb2222", "feishu", "88888888"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw_a = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
    gw_b = ReferenceGateway(protocol="onebot12", self_identity={"platform": "feishu", "user_id": "88888888"})
    try:
        assert await gw_a.connect_reverse(url)
        assert await gw_b.connect_reverse(url)
        assert await gw_a.push_event(_text_event(gw_a, "来自 A"))
        assert await gw_b.push_event(_text_event(gw_b, "来自 B"))
        await collector.wait_for(2)

        by_account = collector.by_account()
        assert set(by_account) == {"acc_aaaa1111", "acc_bbbb2222"}
        ev_a = by_account["acc_aaaa1111"][0]
        ev_b = by_account["acc_bbbb2222"][0]
        assert ev_a.self_identity == {"platform": "qq", "user_id": "100200300"}
        assert ev_b.self_identity == {"platform": "feishu", "user_id": "88888888"}
        assert ev_a.account_id == "acc_aaaa1111" and ev_b.account_id == "acc_bbbb2222"
        assert ev_a.text == "来自 A" and ev_b.text == "来自 B"
        # 解析正常：群消息作用域对齐
        assert ev_a.kind == "message" and ev_a.scope == "group"
        assert server.bound_accounts() == ["acc_aaaa1111", "acc_bbbb2222"]
    finally:
        await _stop_gateways(gw_a, gw_b)
        await server.shutdown()
        await task


# ------------------------------------------------------------------ 路由：绑定 token


async def test_token_binding_and_rejection(tmp_path, caplog):
    """query 绑定 token：校验通过即按 account 投递；校验失败拒绝 1008。[FIXTURE]"""
    repo = _make_repo(tmp_path)  # 无任何绑定：token 路径不依赖 self 反查
    collector = EventCollector()
    caplog.set_level(logging.WARNING, logger="src.transport.ws_multi_account")
    server = MultiAccountWSServer(
        "127.0.0.1",
        0,
        parser_factory=_parser_factory,
        on_event=collector,
        account_repo=repo,
        auth_token_resolver=lambda token: token == "tok-a",
    )
    task, url = await _start_server(server)
    gw = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "999999"})
    try:
        url_bound = url + "?account=acc_cccc3333&token=tok-a"
        assert await gw.connect_reverse(url_bound)
        assert await gw.push_event(_text_event(gw, "token 绑定连接"))
        await collector.wait_for(1)
        assert collector.by_account().keys() == {"acc_cccc3333"}
        ev = collector.events[0][1]
        assert ev.account_id == "acc_cccc3333"
        # 仓库里没有 self 绑定也能投递：token 绑定优先级最高
        assert ev.self_identity == {"platform": "qq", "user_id": "999999"}

        # token 校验失败 → 握手后以 1008 拒绝
        async with websockets.connect(url + "?account=acc_cccc3333&token=bad-token") as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.recv()
            assert exc_info.value.rcvd.code == 1008
        await _wait_until(lambda: "反向 WS 绑定 token 校验失败" in caplog.text, what="token 拒绝日志")
        await _wait_until(lambda: server.connection_count == 1, what="拒绝连接清理")
        assert server.unbound_connection_count == 0
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


async def test_token_conflict_logs_warning(tmp_path, caplog):
    """token 绑定的连接上，事件 self 指向别的账号 → 提示冲突（design.md §4）。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"))
    collector = EventCollector()
    caplog.set_level(logging.WARNING, logger="src.transport.ws_multi_account")
    server = MultiAccountWSServer(
        "127.0.0.1",
        0,
        parser_factory=_parser_factory,
        on_event=collector,
        account_repo=repo,
        auth_token_resolver=lambda token: token == "tok-a",
    )
    task, url = await _start_server(server)
    # self=100200300 绑定到 acc_aaaa1111，但 token 把连接绑到 acc_other
    gw = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
    try:
        assert await gw.connect_reverse(url + "?account=acc_other9999&token=tok-a")
        assert await gw.push_event(_text_event(gw, "冲突帧"))
        await collector.wait_for(1)
        # 按 token 绑定投递，不串到 self 指向的账号
        assert collector.by_account().keys() == {"acc_other9999"}
        assert "身份冲突" in caplog.text
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


# ------------------------------------------------------------------ 路由：unbound 缓冲


async def test_unbound_connection_buffers_then_replays(tmp_path, caplog):
    """unbound 连接：事件缓冲不投递、连接保持；补绑定后后续帧触发回放。[FIXTURE]"""
    repo = _make_repo(tmp_path)  # 起初无绑定
    collector = EventCollector()
    caplog.set_level(logging.WARNING, logger="src.transport.ws_multi_account")
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "555000"})
    try:
        assert await gw.connect_reverse(url)
        assert await gw.push_event(_text_event(gw, "缓冲 1"))
        assert await gw.push_event(_text_event(gw, "缓冲 2"))
        await _wait_until(lambda: server.stats()["buffered_events"] == 2, what="2 帧入缓冲")
        # 连接保持未断（事件仍能写入），且提示管理员补绑定
        assert server.unbound_connection_count == 1
        assert collector.events == []
        assert "请管理员在账号库补绑定" in caplog.text

        # 管理员补绑定（仓库新增 self 绑定）
        repo.upsert(
            AccountRecord(
                account_id="acc_dddd4444", platform_id="qq", display_name="补绑定账号", created_at=2.0, updated_at=2.0
            )
        )
        repo.upsert_binding(
            AccountBinding(
                binding_id="bind_99999999",
                account_id="acc_dddd4444",
                connection_id="conn_test",
                role="both",
                self_identity={"platform": "qq", "user_id": "555000"},
            )
        )
        # 下一帧触发解析 → 绑定 → 回放全部缓冲 + 本帧
        assert await gw.push_event(_text_event(gw, "触发帧"))
        await collector.wait_for(3)
        delivered = collector.by_account()["acc_dddd4444"]
        assert [ev.text for ev in delivered] == ["缓冲 1", "缓冲 2", "触发帧"]
        assert all(ev.account_id == "acc_dddd4444" for ev in delivered)
        assert server.bound_accounts() == ["acc_dddd4444"]
        assert server.stats()["buffered_events"] == 0
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


async def test_unbound_buffer_drops_oldest_when_full(tmp_path, caplog):
    """缓冲满（MAX_BUFFERED_EVENTS）丢旧记日志；绑定后只回放最近 32 条。[FIXTURE]"""
    repo = _make_repo(tmp_path)
    collector = EventCollector()
    caplog.set_level(logging.WARNING, logger="src.transport.ws_multi_account")
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "777000"})
    total = MAX_BUFFERED_EVENTS + 10
    try:
        assert await gw.connect_reverse(url)
        for i in range(1, total + 1):
            assert await gw.push_event(_text_event(gw, "帧 %04d" % i))
        await _wait_until(lambda: server.stats()["event_frames_received"] == total, what="%s 帧全部到达" % total)
        assert server.stats()["buffered_events"] == MAX_BUFFERED_EVENTS
        assert "缓冲已满" in caplog.text

        repo.upsert(
            AccountRecord(
                account_id="acc_eeee5555", platform_id="qq", display_name="补绑定账号", created_at=2.0, updated_at=2.0
            )
        )
        repo.upsert_binding(
            AccountBinding(
                binding_id="bind_88888888",
                account_id="acc_eeee5555",
                connection_id="conn_test",
                role="both",
                self_identity={"platform": "qq", "user_id": "777000"},
            )
        )
        assert await gw.push_event(_text_event(gw, "触发帧"))
        # 32 条缓冲（最旧的 10 条被丢）+ 触发帧 = 33 条
        await collector.wait_for(MAX_BUFFERED_EVENTS + 1)
        delivered = collector.by_account()["acc_eeee5555"]
        assert len(delivered) == MAX_BUFFERED_EVENTS + 1
        assert delivered[0].text == "帧 0011"  # 最旧保留的是第 11 帧
        assert delivered[-1].text == "触发帧"
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


# ------------------------------------------------------------------ OB11 身份识别


async def test_ob11_self_id_resolution(tmp_path):
    """OB11 事件无 self 段，靠 self_id + 默认平台反查绑定。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw = ReferenceGateway(protocol="onebot11", self_identity={"platform": "qq", "user_id": "100200300"})
    try:
        assert await gw.connect_reverse(url)
        event = gw.make_message_event(detail_type="group", group_id=123, user_id=456)
        assert await gw.push_event(event)
        await collector.wait_for(1)
        ev = collector.by_account()["acc_aaaa1111"][0]
        assert ev.account_id == "acc_aaaa1111"
        assert ev.self_identity == {"platform": "qq", "user_id": "100200300"}
        assert ev.kind == "message" and ev.scope == "group"
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


async def test_ob11_get_login_info_probe(tmp_path):
    """OB11 事件连 self_id 都没有：服务主动发 get_login_info 问出身份再绑定。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw = ReferenceGateway(protocol="onebot11", self_identity={"platform": "qq", "user_id": "100200300"})
    try:
        assert await gw.connect_reverse(url)
        event = gw.make_message_event(detail_type="group", group_id=123, user_id=456)
        event.pop("self_id", None)  # 构造「事件里没有任何自身身份」的边界情形
        assert await gw.push_event(event)
        await collector.wait_for(1)
        ev = collector.by_account()["acc_aaaa1111"][0]
        assert ev.account_id == "acc_aaaa1111"
        assert ev.self_identity == {"platform": "qq", "user_id": "100200300"}
        assert ev.kind == "message"  # 首帧本身也被投递（不是只探测不投递）
    finally:
        await _stop_gateways(gw)
        await server.shutdown()
        await task


# ------------------------------------------------------------------ 出站动作


async def test_send_action_routes_per_account(tmp_path):
    """send_action 按账号路由到各自连接；未绑定/离线返回结构化错误不抛。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"), ("acc_bbbb2222", "feishu", "88888888"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw_a = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
    gw_b = ReferenceGateway(protocol="onebot12", self_identity={"platform": "feishu", "user_id": "88888888"})
    try:
        assert await gw_a.connect_reverse(url)
        assert await gw_b.connect_reverse(url)
        # 先各推一条事件确立 self 绑定，出站路由才就绪
        assert await gw_a.push_event(_text_event(gw_a, "A 就绪"))
        assert await gw_b.push_event(_text_event(gw_b, "B 就绪"))
        await collector.wait_for(2)
        await _wait_until(lambda: server.bound_accounts() == ["acc_aaaa1111", "acc_bbbb2222"], what="两条连接绑定就绪")

        result_a = await server.send_action(
            "acc_aaaa1111",
            "send_group_msg",
            {"group_id": "1001", "message": [{"type": "text", "data": {"text": "出站 A"}}]},
        )
        assert result_a["ok"] is True
        assert result_a["data"]["message_id"]
        result_b = await server.send_action(
            "acc_bbbb2222",
            "send_group_msg",
            {"group_id": "2002", "message": [{"type": "text", "data": {"text": "出站 B"}}]},
        )
        assert result_b["ok"] is True
        assert [m["group_id"] for m in gw_a.sent_messages] == ["1001"]
        assert [m["group_id"] for m in gw_b.sent_messages] == ["2002"]

        # 未绑定账号：结构化错误，不抛
        result = await server.send_action("acc_unknown", "send_group_msg", {})
        assert result["ok"] is False
        assert result["error"] == "account_not_bound"

        # 离线：断开 A 后出站失败（路由摘除→not_bound），仍不抛
        await gw_a.disconnect_reverse()
        await _wait_until(lambda: "acc_aaaa1111" not in server.bound_accounts(), what="A 连接清理")
        result = await server.send_action("acc_aaaa1111", "send_group_msg", {})
        assert result["ok"] is False
        assert result["error"] in ("account_offline", "account_not_bound")
    finally:
        await _stop_gateways(gw_a, gw_b)
        await server.shutdown()
        await task


async def test_disconnect_pending_fails_with_connection_error(tmp_path):
    """连接断开时，该连接 _pending 里的等待者拿到 ConnectionError（不挂死）。[CODE]

    用假 WS 驱动 handler：网关腿会回执每一个动作，无法构造「永不回执」的请求，
    故此用例不经过 ReferenceGateway，直接验证断开清理语义。
    """
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    binding_event = json.dumps(
        {
            "type": "message",
            "detail_type": "group",
            "sub_type": "normal",
            "self": {"platform": "qq", "user_id": "100200300"},
            "user_id": "111",
            "group_id": "1001",
            "message_id": "m-1",
            "message": [{"type": "text", "data": {"text": "绑定帧"}}],
        }
    )
    fake = _FakeWS(frames=[binding_event])
    handler_task = asyncio.ensure_future(server._handler(fake))
    try:
        await _wait_until(lambda: server.bound_accounts() == ["acc_aaaa1111"], what="绑定完成")
        # 发出一个永不回执的动作（FakeWS 不响应），然后断开连接
        slow = asyncio.ensure_future(server.send_action("acc_aaaa1111", "send_group_msg", {}))
        await _wait_until(lambda: len(fake.sent) == 1, what="动作已发出")
        fake.end()
        result = await asyncio.wait_for(slow, timeout=5.0)
        assert result["ok"] is False
        assert result["error"] == "connection_closed"
        assert fake.closed is None  # 客户端侧断开，服务端只做清理
    finally:
        await asyncio.wait_for(handler_task, timeout=5.0)
        assert server.bound_accounts() == []


# ------------------------------------------------------------------ 隔离与停机


async def test_one_connection_disconnect_does_not_affect_other(tmp_path):
    """一条连接断开：另一条继续收事件、继续出站，服务不挂。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"), ("acc_bbbb2222", "feishu", "88888888"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw_a = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
    gw_b = ReferenceGateway(protocol="onebot12", self_identity={"platform": "feishu", "user_id": "88888888"})
    try:
        assert await gw_a.connect_reverse(url)
        assert await gw_b.connect_reverse(url)
        await _wait_until(lambda: server.connection_count == 2, what="两条连接就绪")

        await gw_a.disconnect_reverse()
        await _wait_until(lambda: server.connection_count == 1, what="A 已断开清理")

        assert await gw_b.push_event(_text_event(gw_b, "B 仍然在线"))
        await collector.wait_for(1)
        assert collector.by_account().keys() == {"acc_bbbb2222"}
        result = await server.send_action("acc_bbbb2222", "send_group_msg", {"group_id": "2002", "message": "B 出站"})
        assert result["ok"] is True
        assert len(gw_b.sent_messages) == 1
        # 服务仍在监听：还能接受新连接
        gw_c = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
        assert await gw_c.connect_reverse(url)
        await _wait_until(lambda: server.connection_count == 2, what="新连接接入")
        await _stop_gateways(gw_c)
    finally:
        await _stop_gateways(gw_a, gw_b)
        await server.shutdown()
        await task


async def test_shutdown_closes_everything_cleanly(tmp_path):
    """shutdown：关连接、关服务、run 任务结束、未投递事件不泄漏。[FIXTURE]"""
    repo = _make_repo(tmp_path, ("acc_aaaa1111", "qq", "100200300"), ("acc_bbbb2222", "feishu", "88888888"))
    collector = EventCollector()
    server = MultiAccountWSServer("127.0.0.1", 0, parser_factory=_parser_factory, on_event=collector, account_repo=repo)
    task, url = await _start_server(server)
    gw_a = ReferenceGateway(protocol="onebot12", self_identity={"platform": "qq", "user_id": "100200300"})
    gw_b = ReferenceGateway(protocol="onebot12", self_identity={"platform": "feishu", "user_id": "88888888"})
    assert await gw_a.connect_reverse(url)
    assert await gw_b.connect_reverse(url)
    await _wait_until(lambda: server.connection_count == 2, what="两条连接就绪")

    await server.shutdown()
    await asyncio.wait_for(task, timeout=5.0)
    assert task.done()
    assert server.connection_count == 0
    assert server.bound_accounts() == []
    assert server.actual_port is None
    # 连接已被服务端关闭：网关侧写事件失败（不再投递）
    assert await gw_a.push_event(_text_event(gw_a, "停机后")) is False
    assert await gw_b.push_event(_text_event(gw_b, "停机后")) is False
    # 停机后再无投递
    await asyncio.sleep(0.1)
    assert collector.events == []
    await _stop_gateways(gw_a, gw_b)


@pytest.mark.parametrize(("envelope", "state"), [
    ({"status": "async", "retcode": 1}, "unknown"),
    ({"ok": True, "async": True, "data": {"message_id": 7}}, "unknown"),
    ({"status": "ok", "retcode": 10001, "data": {"message_id": 7}}, "failed"),
])
def test_reverse_ws_preserves_send_receipt_state(envelope, state):
    from src.runtime.account_assembly import _receipt_from_result

    result = MultiAccountWSServer._normalize_action_response("acc", "send_group_msg", envelope)
    assert _receipt_from_result(result).state == state
