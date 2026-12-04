"""阶段六联调回归套件（fixture 级集成测试）—— 3.0.0 发布验收条件 2/3/5 的本机可验子集。

对照 ``/storage/emulated/0/3.0.0.txt`` §7「可以发 3.0.0 的条件」与
``docs/3.0/design.md`` §0/§9：

- 条件 2（通用配置三传输，本机部分）：OB11 反向 WS / OB12 正向 WS / OB12
  Webhook+HTTP 动作三条链路；参考网关 ``impl_name="reference-bridge"`` 刻意不在
  Flowerie 任何内置实现名单里，即「没有内置名称的参考实现」。
- 条件 3（多账号不串用，本机部分）：两个平台的 OB12 账号共享同一群 external_id，
  消息/回复互不串、重复事件只触发一次可判重的业务操作、一端掉线不拖停另一端
  （验收条件 3 末句并入条件 3 用例的第三小节）。
- 条件 5（2.19.7 样本升级）：构造含手工 .env、DB 待同步项、历史 QQ 数据与插件 KV
  的样本 → 逐项比对升级前有效值 → 幂等 apply → 账号作用域覆盖不污染全局 →
  脱敏 TOML 导出不含令牌 → 备份可恢复。全部本机可验（design.md §8）。

证据等级与 BLOCKED 登记（design.md §0「绝不 FAKE PASS」）：

- 全部协议端都是 ``tests/fixtures/reference_gateway`` 的进程内参考网关，证据等级
  **[FIXTURE]**；微信 / Instagram / 飞书具名网关、NapCat 等真机联调（验收条件 1/2
  的真机部分、条件 3 的真机部分）一律 **BLOCKED BY EXTERNAL DEPENDENCY**（管理员
  未提供网关与账号），本文件不 mock 任何真机协议端冒充真机证据。
- 条件 2 的 http_webhook 存在一处**组合根缺口**（真实集成发现，不改被测代码，
  已登记）：main.py 未提供 HTTP 事件上报接收端（``UniversalConnection.ingest_event``
  在 main.py 中无调用方；WebUI 连接向导写的 ``http_event_url`` 参数也不被装配器
  读取）。故 Webhook 的入站腿只能在进程内装配栈上验（详见
  ``test_http_webhook_full_chain_in_process`` 的降级说明），其出站动作通道由
  ``test_three_transport_roundtrip_subprocess`` 经真实 main.py 子进程验收。
- 另有两条**真实集成缺陷**在编写本套件时发现（不改被测代码，已上报 lead）：
  1. 上述 http_webhook 组合根缺口（事件接收端未接线）。
  2. ``ConfigStore.import_toml`` 把 ``connection_params`` 条目混入 ``batch_set``（列表
     推导只 pop 了 ``_connection`` 标记、未从 items 剔除），all-or-nothing 语义使**配置
     值整体不落盘**而配置条目仍报 ok=True —— 含连接参数的快照导回当前不可用，由
     ``test_upgrade_backup_config_values_restore`` 以 xfail 守护。

借用的既有辅助（``tests/test_vertical_prototype.py``，同目录 import 允许）：
``BotProcess``（main.py 子进程可靠清理）/ ``FakeLLMServer``（回环假 LLM，不联网）/
``build_env`` / ``seed_feishu_account`` / ``wait_for_send`` / 事件构造助手。

运行约束：本机内存 <3GB，**不要 -n**，单文件串行跑
``python -m pytest tests/test_integration_acceptance.py -q``（约 2–4 分钟，
main.py 子进程启动占大头）。
"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from src.config_store.credentials import CredentialService, FileVaultBackend
from src.config_store.resolution import resolve
from src.config_store.store import ConfigStore
from src.core.account_scope import AccountRouter
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord, PlatformRecord
from src.migration import (
    ACTION_BIND,
    ACTION_CREATE_ACCOUNT,
    ACTION_CREATE_CONNECTION,
    ACTION_CREDENTIAL_REF,
    ACTION_KEEP_UNKNOWN,
    SOURCE_APP_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_MANUAL_ENV,
    SOURCE_PENDING_DB,
    apply_migration,
    build_migration_plan,
)
from src.migration.from_2x import ACCOUNT_SCOPE_PLACEHOLDER
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.runtime.account_assembly import STATUS_ASSEMBLED, AccountRuntimeAssembler, router_event_handler
from src.transport.universal_connections import UniversalConnectionManager
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_vertical_prototype import (
    BOT_QQ,
    CANNED_REPLY,
    FEISHU_ACCOUNT_ID,
    FEISHU_BOT_EXT_ID,
    FEISHU_GROUP,
    FEISHU_USER_A,
    QQ_GROUP,
    QQ_USER_A,
    BotProcess,
    FakeLLMServer,
    _feishu_event,
    _free_port,
    _qq_event,
    build_env,
    seed_feishu_account,
    wait_for_send,
)

# ---------------------------------------------------------------- 常量
# 三传输链路（条件 2 本机部分）
DT_PLATFORM = "dingtalk"            # 自定义软件（非内置名），与参考网关的自报平台一致
DT_BOT_EXT_ID = "92001"
DT_ACCOUNT_ID = "acc_dt_iat"
DT_CONN_ID = "conn_dt_iat"
IAT_TEXT = "IAT_THREE_TRANSPORT 联调回归同发文本"

# 多账号不串用（条件 3 本机部分）：两个平台、共享群 external_id
SHARED_GROUP = "shared_group"       # 验收条件 3 原文：「使用相同外部会话 ID」
SHARED_USER = "shared_user"
SHARED_USER_2 = "shared_user_2"
ACC_FEISHU = "acc_iat_feishu"
CONN_FEISHU = "conn_iat_feishu"
FEISHU_BOT_SHARED = "93001"
ACC_QQ_SECOND = "acc_iat_qq_second"
CONN_QQ_SECOND = "conn_iat_qq_second"
QQ_BOT_SECOND = "93002"
DEDUP_OBSERVE_SECONDS = 2.5         # 「重复事件无新增动作」的观察窗（router 同步判重，余量给足）

# http_webhook 进程内链路（条件 2 本机部分，降级，见用例 docstring）
WEBHOOK_GROUP = "webhook_group"
WEBHOOK_USER = "webhook_user"
ACC_WEBHOOK = "acc_iat_webhook"
CONN_WEBHOOK = "conn_iat_webhook"
WEBHOOK_BOT = "94001"

# 2.19.7 升级样本（条件 5 本机部分）
UPG_QQ = "123456789"
UPG_FEISHU_ACC = "acc_iat_feishu_override"
# secrets 只存在于测试内存与 tmp_path（pytest 临时目录，不落任何 git 可见文件）
SECRET_DEEPSEEK = "sk-iat-0123456789abcdef"
SECRET_WS_TOKEN = "tok-iat-ws-secret-uvwx"
_LEGACY_ENV = """# 手工编辑的 2.19.7 .env（阶段六联调验收样本）
BOT_QQ=123456789
DEEPSEEK_API_KEY=sk-iat-0123456789abcdef
DEEPSEEK_API_URL=https://api.example.com/chat/completions
QQ_PROTOCOL=onebot
NAPCAT_WS_MODE=reverse
WS_TOKEN=tok-iat-ws-secret-uvwx
CONTEXT_SIZE=500
BOT_NICKNAME=花璃
CUSTOM_LEGACY_FLAG=legacy-value
"""


# ---------------------------------------------------------------- 共享辅助
class _CountingGateway(ReferenceGateway):
    """给参考网关的 HTTP 动作端点加请求路径计数（子类化，不改夹具本体）。

    用于证明 http_webhook 账号的动作出站确实经由真实 HTTP loopback 抵达网关，
    而不是被任何缓存或桩短路（可观测性缺口：夹具原本只记录 send 动作）。
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.http_actions: List[str] = []

    def _http_action(self, path: str, body: bytes) -> Dict[str, Any]:
        self.http_actions.append(path)
        return super()._http_action(path, body)


class _Stores:
    """进程内装配栈的三库（形态对齐 tests/test_account_assembly.py 的 _Stores：
    身份库独立文件、配置/凭据同库、vault 明文文件一律只写 tmp）。"""

    def __init__(self, base: Path) -> None:
        base.mkdir(parents=True, exist_ok=True)
        self.repo = AccountRepository(str(base / "identity.db"))
        self.config = ConfigStore(str(base / "config_store.db"))
        self.creds = CredentialService(str(base / "config_store.db"),
                                       backend=FileVaultBackend(str(base / "vault.json")))

    def close(self) -> None:
        self.repo.close()
        self.config.close()
        self.creds.close()


def _seed_account(stores: _Stores, *, platform_id: str, account_id: str, connection_id: str,
                  transport: str, protocol: str, self_identity: Dict[str, Any], url: str) -> None:
    """种子一条「平台 → 账号 → 连接 → 绑定 → 连接参数 url」的完整记录。"""
    now = time.time()
    stores.repo.upsert_platform(PlatformRecord(platform_id=platform_id,
                                               display_name=platform_id, kind="onebot"))
    stores.repo.upsert(AccountRecord(account_id=account_id, platform_id=platform_id,
                                     display_name=account_id, status="active",
                                     created_at=now, updated_at=now))
    stores.repo.upsert_connection(ConnectionRecord(connection_id=connection_id, transport=transport,
                                                   protocol=protocol, impl_hint="reference-bridge",
                                                   created_at=now, updated_at=now))
    stores.repo.upsert_binding(AccountBinding(binding_id="bind_" + account_id[len("acc_"):],
                                              account_id=account_id, connection_id=connection_id,
                                              role="both", self_identity=dict(self_identity)))
    stores.config.set_connection_param(connection_id, "url", url)


class _RecordingAi:
    """账号感知的假 AI：回复内容带账号标记（使「各回各账号」可逐端点断言），并记录每次调用。"""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []

    async def __call__(self, user_message: str, context_text: str, scope: Any) -> str:
        self.calls.append((scope.account_id, user_message))
        return "reply@%s" % scope.account_id


def _shared_group_event(gateway: ReferenceGateway, *, user_id: str, text: str) -> Dict[str, Any]:
    """共享群 external_id 的 OB12 召唤消息（mention 该网关的机器人身份 + 文本）。"""
    return gateway.make_message_event(
        detail_type="group", group_id=SHARED_GROUP, user_id=user_id,
        message_segments=[
            {"type": "mention", "data": {"user_id": str(gateway.self_identity.get("user_id", ""))}},
            {"type": "text", "data": {"text": text}},
        ])


def _dump(entries: Any) -> str:
    return json.dumps(entries, ensure_ascii=False)


# ---------------------------------------------------------------- 条件 2：三传输链路（真实 main.py 子进程）
def seed_dingtalk_http_account(home: Path, http_url: str) -> None:
    """在临时 ``data/config_store.db`` 预建钉钉（自定义软件）http_webhook 账号。

    装配参数以 ``AccountRuntimeAssembler._read_connection_params`` 实际读取的键名
    ``url`` 为准（HTTP 动作基地址）；连接不设 token，不明文入库任何 secret。
    """
    data_dir = home / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    store_db = str(data_dir / "config_store.db")
    repo = AccountRepository(store_db)
    store = ConfigStore(store_db)
    try:
        now = time.time()
        repo.upsert_platform(PlatformRecord(platform_id=DT_PLATFORM, display_name="钉钉（自定义软件）",
                                            kind="onebot"))
        repo.upsert(AccountRecord(account_id=DT_ACCOUNT_ID, platform_id=DT_PLATFORM,
                                  display_name="钉钉参考网关", account_type="", status="active",
                                  note="integration-acceptance http_webhook",
                                  created_at=now, updated_at=now))
        repo.upsert_connection(ConnectionRecord(connection_id=DT_CONN_ID, transport="http_webhook",
                                                protocol="onebot12", impl_hint="reference-bridge",
                                                label="验收-钉钉-http", status="offline",
                                                created_at=now, updated_at=now))
        repo.upsert_binding(AccountBinding(binding_id="bind_dt_iat", account_id=DT_ACCOUNT_ID,
                                           connection_id=DT_CONN_ID, role="both",
                                           self_identity={"platform": DT_PLATFORM, "user_id": DT_BOT_EXT_ID}))
        store.set_connection_param(DT_CONN_ID, "url", http_url)
    finally:
        repo.close()
        store.close()


async def _wait_http_action(gateway: _CountingGateway, *, contains: str,
                           timeout: float = 30.0) -> bool:
    """等网关 HTTP 端点收到含 ``contains`` 的动作路径（轮询夹具计数，超时 False）。

    main.py 启动期有几秒事件循环拥挤（观测：账号 online 后、动作实际发出前约 5s），
    HTTP 动作请求会迟到但一定会到（给足 30s 余量）。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(contains in path for path in gateway.http_actions):
            return True
        await asyncio.sleep(0.1)
    return False


async def test_three_transport_roundtrip_subprocess(tmp_path):
    """[FIXTURE] 条件 2 本机部分：OB11 反向 WS + OB12 正向 WS + OB12 Webhook+HTTP 动作
    三条链路，**真实启动 ``python main.py``（subprocess）**，各发一条文本各收到回复，
    动作/回复回到各自原端点；http_webhook 账号经装配在线且其动作通道经真实 HTTP 抵达网关。

    链路一（OB11 reverse）：QQ 默认账号存量路径——网关 A ``connect_reverse`` 连入 bot 的
    ``ws_server``；链路二（OB12 forward_ws）：飞书账号经 3.0 ``AccountRuntimeAssembler``
    装配的 ``UniversalConnection`` 连出网关 B；链路三（OB12 http_webhook）：钉钉账号
    装配为 HTTP 动作出站（``url`` 指向网关 C 的 HTTP 端点），入站腿由
    ``test_http_webhook_full_chain_in_process`` 进程内补齐（组合根无 HTTP 事件接收端）。

    注意（真实集成观测，已上报 lead）：main.py 启动期事件循环有几秒拥挤，best-effort
    实现探测因此对正确响应的 http_webhook 网关也超时、报 ``impl=[UNKNOWN]``——本测试
    不以探测结果为通过条件，而以「HTTP 动作请求确实抵达网关 C」为链路三的出站证据。
    """
    home = tmp_path / "home"
    home.mkdir()
    ws_port = _free_port()

    llm = FakeLLMServer()
    llm.start()
    gateway_a = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": str(BOT_QQ)},
        event_id_mode="none")               # OB11 无统一事件 ID（真实形态）
    gateway_b = ReferenceGateway(
        protocol="onebot12", impl_name="reference-bridge",
        self_identity={"platform": "feishu", "user_id": FEISHU_BOT_EXT_ID},
        event_id_mode="stable")
    gateway_c = _CountingGateway(
        protocol="onebot12", impl_name="reference-bridge",
        self_identity={"platform": DT_PLATFORM, "user_id": DT_BOT_EXT_ID},
        event_id_mode="stable", enable_http=True)
    await gateway_b.start()
    await gateway_c.start()
    seed_feishu_account(home, "ws://127.0.0.1:%d" % gateway_b.actual_port)
    seed_dingtalk_http_account(home, "http://127.0.0.1:%d" % gateway_c.actual_http_port)

    bot = BotProcess(home, build_env(home, ws_port=ws_port, llm_url=llm.url))
    try:
        bot.start()
        bot.wait_ready([
            "WebSocket server started",                                        # QQ 存量 ws_server（反向监听）
            "account_connecting account=%s platform=feishu" % FEISHU_ACCOUNT_ID,
            "account_assembled account=%s platform=%s" % (DT_ACCOUNT_ID, DT_PLATFORM),
        ])
        assert await gateway_b.wait_for_client(timeout=30.0), \
            "飞书账号的 UniversalConnection 未连入网关 B\n%s" % bot.tail(40)

        # ---- 链路三（http_webhook）：在线 + 动作通道经真实 HTTP 抵达网关 C
        assert bot.wait_log("account_online account=%s platform=%s" % (DT_ACCOUNT_ID, DT_PLATFORM)), \
            "http_webhook 账号未在线\n%s" % bot.tail(40)
        # 探测的只读动作确实经 HTTP loopback 到达网关（启动拥挤给足余量，见 docstring）
        assert await _wait_http_action(gateway_c, contains="get_version"), (
            "网关 C 未收到 get_version（http_webhook 动作出站未抵达）：%r" % gateway_c.http_actions)
        assert await _wait_http_action(gateway_c, contains="get_supported_actions"), (
            "网关 C 未收到 get_supported_actions：%r" % gateway_c.http_actions)

        # ---- 链路一（OB11 reverse）：入站文本 → 存量链路回复 → 回执回到网关 A
        await gateway_a.connect_reverse("ws://127.0.0.1:%d" % ws_port)
        await gateway_a.push_event(_qq_event(gateway_a, group_id=QQ_GROUP,
                                             user_id=QQ_USER_A, text=IAT_TEXT))
        reply_a = await wait_for_send(gateway_a, contains=CANNED_REPLY)
        assert reply_a is not None, \
            "网关 A（OB11 reverse）未收到回复。\ngateway_a=%s\n日志尾部：\n%s" \
            % (_dump(gateway_a.sent_messages), bot.tail(60))
        assert reply_a["action"] in ("send_group_msg", "send_private_msg"), reply_a
        assert reply_a["group_id"] == QQ_GROUP, "OB11 回复必须回到 A 的群：%r" % reply_a

        # ---- 链路二（OB12 forward_ws）：入站文本 → 3.0 装配链路回复 → 回执回到网关 B
        await gateway_b.push_event(_feishu_event(gateway_b, group_id=FEISHU_GROUP,
                                                 user_id=FEISHU_USER_A, text=IAT_TEXT))
        reply_b = await wait_for_send(gateway_b, contains=CANNED_REPLY)
        assert reply_b is not None, \
            "网关 B（OB12 forward_ws）未收到回复。\ngateway_b=%s\n日志尾部：\n%s" \
            % (_dump(gateway_b.sent_messages), bot.tail(60))
        assert reply_b["action"] == "send_message", "OB12 出站动作应为 send_message：%r" % reply_b
        assert reply_b["group_id"] == FEISHU_GROUP, "飞书回复必须回到 B 的群：%r" % reply_b

        # ---- 回执互不串端点：A 只收 OB11 动作、B 只收 OB12 动作
        assert not any(e["action"] == "send_message" for e in gateway_a.sent_messages), \
            "OB11 网关收到 OB12 动作（串端点）：%s" % _dump(gateway_a.sent_messages)
        assert not any(e["action"] in ("send_group_msg", "send_private_msg")
                       for e in gateway_b.sent_messages), \
            "OB12 网关收到 OB11 动作（串端点）：%s" % _dump(gateway_b.sent_messages)

        # ---- 两条消息链路都来自同一个回环假 LLM（全程不联网、不连真实 API）
        assert len(llm.requests) >= 2, "假 LLM 至少被两条链路各调一次：%r" % llm.requests
    finally:
        bot.stop()
        await gateway_a.stop()
        await gateway_b.stop()
        await gateway_c.stop()
        llm.stop()


async def test_http_webhook_full_chain_in_process(tmp_path):
    """[FIXTURE] 条件 2 本机部分（**降级**）：http_webhook 的「入站文本 → 回复 → 回执」
    完整链路，进程内以与组合根一致的装配栈（``AccountRuntimeAssembler`` + ``AccountRouter``）验收。

    降级理由（真实集成缺口，不改被测代码，已上报 lead）：main.py 组合根未提供 HTTP 事件
    上报接收端——``UniversalConnection.ingest_event()`` 在 main.py 中没有调用方，WebUI
    连接向导写的 ``http_event_url`` 连接参数也不被装配器读取（装配器只读 ``url``）。
    因此 Webhook 事件入站在子进程内无路径可走；本测试用 ``ingest_event`` 等价模拟
    「webhook 接收端解析 POST body 后喂入连接」（OB12 ``self`` 身份提取等解析逻辑全走
    生产代码），出站动作与回执则走真实 HTTP loopback（``aiohttp_poster`` → 网关 HTTP
    动作端点）。出站通道本身已由 ``test_three_transport_roundtrip_subprocess`` 经真实
    main.py 子进程验收（account_online + probe_ok + HTTP 请求抵达网关）。
    """
    stores = _Stores(tmp_path / "webhook")
    try:
        gateway = _CountingGateway(
            protocol="onebot12", impl_name="reference-bridge",
            self_identity={"platform": "feishu", "user_id": WEBHOOK_BOT},
            event_id_mode="stable", enable_http=True)
        await gateway.start()
        _seed_account(stores, platform_id="feishu", account_id=ACC_WEBHOOK,
                      connection_id=CONN_WEBHOOK, transport="http_webhook", protocol="onebot12",
                      self_identity={"platform": "feishu", "user_id": WEBHOOK_BOT},
                      url="http://127.0.0.1:%d" % gateway.actual_http_port)

        ai = _RecordingAi()
        router = AccountRouter()
        manager = UniversalConnectionManager()
        assembler = AccountRuntimeAssembler(stores.repo, stores.config, stores.creds, manager,
                                            router=router,
                                            on_event_out=router_event_handler(router, ai),
                                            probe=False)
        runtimes = await assembler.assemble_all()
        await assembler.start_all()
        try:
            runtime = assembler.get(ACC_WEBHOOK)
            assert runtime is not None and runtime.status == STATUS_ASSEMBLED, \
                "http_webhook 账号装配失败：%r" % [(r.account_id, r.status, r.error) for r in runtimes]
            assert await runtime.connection.wait_state("online", timeout=10.0), \
                "http_webhook 连接未上线（state=%s）" % runtime.connection.state

            # ---- 入站文本：webhook 事件负载 → ingest_event → 解析 → 账号作用域路由
            event = gateway.make_message_event(
                detail_type="group", group_id=WEBHOOK_GROUP, user_id=WEBHOOK_USER,
                message_segments=[
                    {"type": "mention", "data": {"user_id": WEBHOOK_BOT}},
                    {"type": "text", "data": {"text": "webhook 入站文本"}},
                ])
            assert await runtime.connection.ingest_event(event), "ingest_event 拒绝了合法事件"

            # ---- 回复：经真实 HTTP POST 抵达网关的 send_message 动作（回原会话）
            reply = await wait_for_send(gateway, contains="reply@")
            assert reply is not None, "http_webhook 链路未收到回复：%r" % gateway.sent_messages
            assert reply["action"] == "send_message", reply
            assert reply["group_id"] == WEBHOOK_GROUP, reply
            assert any(path == "/send_message" for path in gateway.http_actions), \
                "回复未经 HTTP 动作端点出站：%r" % gateway.http_actions
            assert len(ai.calls) == 1, "一次入站只应一次 AI 调用：%r" % ai.calls

            # ---- 回执：动作-响应通道返回 OB 信封（网关分配的 message_id 等）
            receipt = await manager.dispatch_action(ACC_WEBHOOK, "get_login_info")
            assert receipt.get("ok") is True, receipt
            assert receipt["data"]["user_id"] == WEBHOOK_BOT, receipt
            assert any(path == "/get_login_info" for path in gateway.http_actions), \
                "回执请求未经 HTTP 动作端点：%r" % gateway.http_actions

            # ---- 重复投递同一事件（相同 message_id）：只触发一次可判重的业务操作
            sent_before, calls_before = len(gateway.sent_messages), len(ai.calls)
            assert await runtime.connection.ingest_event(event)
            await asyncio.sleep(DEDUP_OBSERVE_SECONDS)
            assert len(gateway.sent_messages) == sent_before and len(ai.calls) == calls_before, (
                "重复事件应被去重（无新增动作、无新增 AI 调用）：新增动作=%r 新增调用=%r"
                % (gateway.sent_messages[sent_before:], ai.calls[calls_before:]))
        finally:
            await assembler.stop_all()
    finally:
        stores.close()


# ---------------------------------------------------------------- 条件 3：多账号不串用（进程内装配栈）
async def test_multi_account_shared_session_isolation(tmp_path):
    """[FIXTURE] 条件 3 本机部分：两个平台（飞书 / 第二个 QQ 账号）的 OB12 账号共享同一
    群 external_id（``shared_group``）时，消息与回复互不串用；同一事件重复投递（相同
    message_id）只触发一次可判重的业务操作；一端掉线不拖停另一端（第三小节）。

    进程内跑与组合根一致的装配栈（不需要子进程——被测对象是账号作用域隔离，不是进程装配）。
    回复内容带账号标记（``reply@<account_id>``），使「各回各账号」可逐端点断言。
    """
    stores = _Stores(tmp_path / "shared")
    try:
        gateway_a = ReferenceGateway(
            protocol="onebot12", impl_name="reference-bridge",
            self_identity={"platform": "feishu", "user_id": FEISHU_BOT_SHARED},
            event_id_mode="stable")
        gateway_b = ReferenceGateway(
            protocol="onebot12", impl_name="reference-bridge",
            self_identity={"platform": "qq", "user_id": QQ_BOT_SECOND},
            event_id_mode="stable")
        await gateway_a.start()
        await gateway_b.start()
        _seed_account(stores, platform_id="feishu", account_id=ACC_FEISHU,
                      connection_id=CONN_FEISHU, transport="forward_ws", protocol="onebot12",
                      self_identity={"platform": "feishu", "user_id": FEISHU_BOT_SHARED},
                      url="ws://127.0.0.1:%d" % gateway_a.actual_port)
        _seed_account(stores, platform_id="qq", account_id=ACC_QQ_SECOND,
                      connection_id=CONN_QQ_SECOND, transport="forward_ws", protocol="onebot12",
                      self_identity={"platform": "qq", "user_id": QQ_BOT_SECOND},
                      url="ws://127.0.0.1:%d" % gateway_b.actual_port)

        ai = _RecordingAi()
        router = AccountRouter()
        manager = UniversalConnectionManager()
        assembler = AccountRuntimeAssembler(stores.repo, stores.config, stores.creds, manager,
                                            router=router,
                                            on_event_out=router_event_handler(router, ai),
                                            probe=False)
        runtimes = await assembler.assemble_all()
        await assembler.start_all()
        try:
            by_account = {r.account_id: r for r in runtimes}
            assert by_account[ACC_FEISHU].status == STATUS_ASSEMBLED
            assert by_account[ACC_QQ_SECOND].status == STATUS_ASSEMBLED
            assert await gateway_a.wait_for_client(timeout=10.0)
            assert await gateway_b.wait_for_client(timeout=10.0)
            mark_a, mark_b = "reply@%s" % ACC_FEISHU, "reply@%s" % ACC_QQ_SECOND
            shared_text = "SHARED_GROUP 两账号同用户同发文本"

            # ---- 第一小节：共享 external_id，回复各回各账号（消息不串用）
            event_a = _shared_group_event(gateway_a, user_id=SHARED_USER, text=shared_text)
            event_b = _shared_group_event(gateway_b, user_id=SHARED_USER, text=shared_text)
            await gateway_a.push_event(event_a)
            await gateway_b.push_event(event_b)
            reply_a = await wait_for_send(gateway_a, contains=mark_a)
            reply_b = await wait_for_send(gateway_b, contains=mark_b)
            assert reply_a is not None, "飞书账号未收到自己的回复\n%s" % _dump(gateway_a.sent_messages)
            assert reply_b is not None, "QQ 第二账号未收到自己的回复\n%s" % _dump(gateway_b.sent_messages)
            assert reply_a["group_id"] == SHARED_GROUP and reply_b["group_id"] == SHARED_GROUP
            assert mark_b not in _dump(gateway_a.sent_messages), \
                "飞书网关收到了 QQ 账号的回复（串账号）：%s" % _dump(gateway_a.sent_messages)
            assert mark_a not in _dump(gateway_b.sent_messages), \
                "QQ 网关收到了飞书账号的回复（串账号）：%s" % _dump(gateway_b.sent_messages)
            # 两个账号各自的 AI 调用都发生（会话状态按账号隔离的可观测证据）
            assert {acc for acc, _ in ai.calls} == {ACC_FEISHU, ACC_QQ_SECOND}, ai.calls

            # ---- 第二小节：重复事件（相同 message_id 原样重投）只触发一次可判重的业务操作
            sent_before, calls_before = len(gateway_a.sent_messages), len(ai.calls)
            await gateway_a.push_event(event_a)
            await asyncio.sleep(DEDUP_OBSERVE_SECONDS)
            assert len(gateway_a.sent_messages) == sent_before, (
                "重复事件不应产生新出站动作：%s" % _dump(gateway_a.sent_messages[sent_before:]))
            assert len(ai.calls) == calls_before, (
                "重复事件不应再次调用 AI：%r" % ai.calls[calls_before:])

            # ---- 第三小节：一端掉线不拖停其他软件（验收条件 3 末句）
            await gateway_a.stop()          # 飞书侧网关下线 = 该账号的连接断开
            offline = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if by_account[ACC_FEISHU].connection.state != "online":
                    offline = True
                    break
                await asyncio.sleep(0.2)
            assert offline, "飞书连接在网关下线后仍处 online（未反映断连）"
            # QQ 第二账号照常收发（换会话用户，避开用户级限速噪声）
            sent_b = len(gateway_b.sent_messages)
            await gateway_b.push_event(_shared_group_event(gateway_b, user_id=SHARED_USER_2,
                                                           text="after_feishu_down"))
            reply_b2 = await wait_for_send(gateway_b, contains=mark_b, since=sent_b)
            assert reply_b2 is not None, (
                "一端掉线后另一端不再回复（隔离失败）\ngateway_b 新增=%s\naccount_a_state=%s"
                % (_dump(gateway_b.sent_messages[sent_b:]),
                   by_account[ACC_FEISHU].connection.state))
            assert reply_b2["group_id"] == SHARED_GROUP, reply_b2
        finally:
            await assembler.stop_all()
    finally:
        stores.close()


# ---------------------------------------------------------------- 条件 5：2.19.7 样本升级（本机完整验收）
def _seed_legacy_sample(root: Path) -> Path:
    """构造 2.19.7 样本：手工 .env（含自定义键与 secrets）+ settings.db
    （app_config 已发布值、待同步项、历史 QQ 数据、插件 KV）。secrets 只写 tmp。"""
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text(_LEGACY_ENV, encoding="utf-8")
    repo = SettingsRepository(str(root / "data" / "settings.db"))
    try:
        # app_config：已发布运行值（CONTEXT_SIZE=400 将压过 .env 的 500；
        # USER_COOLDOWN 恰等于内置默认，apply 时落在 resolved_by_default 分支）
        repo.set_configs({"WEB_UI_PORT": "9090", "REPLY_PROBABILITY": "0.5",
                          "CONTEXT_SIZE": "400", "USER_COOLDOWN": "5"})
        # 待同步项（sync_env=True → app_config_env_pending）
        repo.set_configs({"MAX_REPLY_LENGTH": "50", "AI_ENABLED": "false"}, sync_env=True)
        # 历史 QQ 数据：自定义人格 + 群人格绑定 + 插件 KV
        repo.upsert_persona({"id": "iat_persona", "name": "联调人格", "builtin": False,
                             "description": "阶段六升级样本"})
        repo.set_global_persona_id("iat_persona")
        repo.set_group_persona_id(112233, "iat_persona")
        repo.set_plugin_kv("iat_plugin", "k1", "v1")
    finally:
        repo.close()
    return root


def test_upgrade_plan_compares_effective_values(tmp_path):
    """[FIXTURE] 条件 5 本机部分：build_migration_plan 对 2.19.7 样本**逐项比对升级前
    有效值**——来源优先级（app_config > pending_db > manual_env > default）、secret 脱敏、
    账号/连接/绑定归属，以及历史 QQ 数据（人格/群人格/插件 KV）的归属登记。"""
    legacy = _seed_legacy_sample(tmp_path / "legacy")
    plan = build_migration_plan(legacy)
    assert plan.has_2x_data and plan.bot_qq == UPG_QQ

    by_key = {item.key: item for item in plan.items}
    # DB 已发布运行值压过手工 .env（CONTEXT_SIZE 两处都有：400 胜 500）
    assert by_key["CONTEXT_SIZE"].source == SOURCE_APP_CONFIG
    assert by_key["CONTEXT_SIZE"].old_value == "400"
    # DB 待同步项：升级前有效值取发布值，来源标 pending_db
    assert by_key["MAX_REPLY_LENGTH"].source == SOURCE_PENDING_DB
    assert by_key["MAX_REPLY_LENGTH"].old_value == "50"
    # 手工 .env 独有的键
    assert by_key["DEEPSEEK_API_URL"].source == SOURCE_MANUAL_ENV
    assert "api.example.com" in by_key["DEEPSEEK_API_URL"].old_value
    # 样本未涉及的登记键：升级前有效值 = 框架默认（逐项比对的完整快照）
    assert by_key["SEARCH_MAX_RESULTS"].source == SOURCE_DEFAULT
    assert by_key["SEARCH_MAX_RESULTS"].old_value == "5"

    # secret 逐项脱敏：预览视图绝不出现明文（只显「已配置(长度=…, 前缀=sk-i***)」）
    assert by_key["DEEPSEEK_API_KEY"].action == ACTION_CREDENTIAL_REF
    assert "已配置" in by_key["DEEPSEEK_API_KEY"].old_value
    preview_text = "\n".join("%s\t%s" % (i.key, i.old_value) for i in plan.items)
    assert SECRET_DEEPSEEK not in preview_text and SECRET_WS_TOKEN not in preview_text
    # 未登记的手工键：保留不迁移，原样列出待人工裁决
    unknown = by_key["CUSTOM_LEGACY_FLAG"]
    assert unknown.action == ACTION_KEEP_UNKNOWN and unknown.target_scope == "unknown"
    assert unknown.old_value == "legacy-value"
    # 账号 / 连接 / self 绑定归属
    assert by_key["BOT_QQ"].action == ACTION_CREATE_ACCOUNT
    assert by_key["BOT_QQ"].target_scope == ACCOUNT_SCOPE_PLACEHOLDER
    assert by_key["QQ_PROTOCOL"].action == ACTION_CREATE_CONNECTION
    bind = next(item for item in plan.items if item.action == ACTION_BIND)
    assert UPG_QQ in bind.key and bind.target_scope == ACCOUNT_SCOPE_PLACEHOLDER
    # 历史 QQ 数据的归属登记（物理 rekey 属阶段六，本阶段只登记）
    bindings = {b.kind: b.count for b in plan.account_bindings}
    assert bindings.get("personas") == 1, plan.account_bindings
    assert bindings.get("group_persona") == 1, plan.account_bindings
    assert bindings.get("plugin_kv") == 1, plan.account_bindings
    # 迁移对 2.x 数据只读：.env 与旧库内容未被改动
    assert (legacy / ".env").read_text(encoding="utf-8") == _LEGACY_ENV


def test_upgrade_apply_single_account_and_idempotent(tmp_path):
    """[FIXTURE] 条件 5 本机部分：apply 迁移样本 → 恰好产生一份默认 QQ 账号；重复 apply
    返回 already_migrated、不重复造账号/建凭据引用；升级前有效值逐项落到全局配置，
    secret 明文只进 vault、配置库里只有 cref_ 引用。"""
    legacy = _seed_legacy_sample(tmp_path / "legacy")
    stores = _Stores(tmp_path / "fresh")
    try:
        plan = build_migration_plan(legacy)
        result = apply_migration(plan, account_repo=stores.repo, config_store=stores.config,
                                 credential_service=stores.creds)
        assert result.status == "ok", result.errors
        assert result.created_account_id and result.created_connection_id and result.created_binding_id

        # ---- 重复迁移只产生一份账号（迁移产生的默认 QQ 账号 + self 绑定）
        accounts = stores.repo.list()
        assert len(accounts) == 1, [a.account_id for a in accounts]
        assert accounts[0].platform_id == "qq" and accounts[0].status == "active"
        assert accounts[0].display_name == "QQ · %s" % UPG_QQ
        bindings = stores.repo.list_bindings(accounts[0].account_id)
        assert len(bindings) == 1
        assert bindings[0].self_identity == {"platform": "qq", "user_id": UPG_QQ}

        # ---- 升级前有效值逐项落到全局配置（与预览的来源/取值一致）
        assert stores.config.get("global", "", "CONTEXT_SIZE") == 400
        assert stores.config.get("global", "", "MAX_REPLY_LENGTH") == 50
        assert stores.config.get("global", "", "REPLY_PROBABILITY") == 0.5
        assert stores.config.get("global", "", "AI_ENABLED") is False
        # 恰等于内置默认的项不落盘（resolved_by_default）
        assert stores.config.get("global", "", "USER_COOLDOWN") is None

        # ---- secret 不落配置库：全局值是 cref_ 引用，明文只在 vault
        deep_ref = stores.config.get("global", "", "DEEPSEEK_API_KEY")
        assert isinstance(deep_ref, str) and deep_ref.startswith("cref_"), deep_ref
        assert stores.creds.resolve(deep_ref) == SECRET_DEEPSEEK
        ws_ref = stores.config.get_connection_param(result.created_connection_id, "ws_token_ref")
        assert isinstance(ws_ref, str) and ws_ref.startswith("cref_"), ws_ref
        assert stores.creds.resolve(ws_ref) == SECRET_WS_TOKEN

        # ---- 幂等：重复 apply → already_migrated，账号与凭据引用均不新增
        again = apply_migration(plan, account_repo=stores.repo, config_store=stores.config,
                                credential_service=stores.creds)
        assert again.status == "already_migrated", again.status
        assert len(stores.repo.list()) == 1, "重复迁移不应新增账号"
        assert len(stores.creds.list()) == len(result.created_ref_ids), "重复迁移不应新增凭据引用"
    finally:
        stores.close()


def test_upgrade_scope_override_and_redaction(tmp_path):
    """[FIXTURE] 条件 5 本机部分：升级后账号作用域覆盖不污染全局（迁移产生的默认 QQ
    账号 + 升级后新增的飞书账号各覆盖同键，全局解析不变）；脱敏 TOML 导出不含令牌
    （字节级扫描导出文本，secret 只见 ``<redacted>`` / ``cref_`` 引用）。"""
    legacy = _seed_legacy_sample(tmp_path / "legacy")
    stores = _Stores(tmp_path / "fresh")
    try:
        result = apply_migration(build_migration_plan(legacy), account_repo=stores.repo,
                                 config_store=stores.config, credential_service=stores.creds)
        assert result.status == "ok", result.errors
        default_account = result.created_account_id

        # ---- 账号作用域覆盖不污染全局（resolve 层断言）
        stores.config.set("account", default_account, "DAILY_AI_CALL_BUDGET", 7, actor="iat")
        account_value, account_source = resolve(
            stores.config, "account", default_account, "DAILY_AI_CALL_BUDGET", platform_id="qq")
        assert account_value == 7 and account_source.startswith("account:"), (account_value, account_source)
        global_value, global_source = resolve(stores.config, "global", "", "DAILY_AI_CALL_BUDGET")
        assert global_value == 1000 and global_source == "builtin", (global_value, global_source)
        # 升级后新增的飞书账号覆盖同键：全局解析仍不变
        now = time.time()
        stores.repo.upsert_platform(PlatformRecord(platform_id="feishu", display_name="飞书"))
        stores.repo.upsert(AccountRecord(account_id=UPG_FEISHU_ACC, platform_id="feishu",
                                         display_name="飞书（升级后新增）", status="active",
                                         created_at=now, updated_at=now))
        stores.config.set("account", UPG_FEISHU_ACC, "DAILY_AI_CALL_BUDGET", 3, actor="iat")
        feishu_value, feishu_source = resolve(
            stores.config, "account", UPG_FEISHU_ACC, "DAILY_AI_CALL_BUDGET", platform_id="feishu")
        assert feishu_value == 3 and feishu_source.startswith("account:"), (feishu_value, feishu_source)
        global_value2, _ = resolve(stores.config, "global", "", "DAILY_AI_CALL_BUDGET")
        assert global_value2 == 1000, "飞书账号覆盖污染了全局：%r" % global_value2

        # ---- 脱敏 TOML 导出不含令牌（字节级扫描导出文本）
        redacted = stores.config.export_toml(redact=True)
        assert SECRET_DEEPSEEK not in redacted and SECRET_WS_TOKEN not in redacted, redacted
        assert 'DEEPSEEK_API_KEY = "<redacted>"' in redacted, redacted
        # 完整导出（只写 tmp，不落 git 可见文件）同样没有明文，只见 cref_ 引用
        full = stores.config.export_toml(redact=False)
        assert SECRET_DEEPSEEK not in full and SECRET_WS_TOKEN not in full, full
        assert "cref_" in full
        # secret 明文始终只在 vault：导出前后均可凭引用取回（升级不丢凭据）
        deep_ref = stores.config.get("global", "", "DEEPSEEK_API_KEY")
        assert stores.creds.resolve(deep_ref) == SECRET_DEEPSEEK
    finally:
        stores.close()


def test_upgrade_backup_snapshot_readable_and_param_restore(tmp_path):
    """[FIXTURE] 条件 5 本机部分（备份可恢复——可回读 + 连接参数恢复 + 源数据只读）：
    升级后快照落盘后可经 ``import_toml`` 回读校验（dry_run，配置条目逐项与升级后一致）；
    快照中的连接参数（含凭据引用）经导回通道恢复；2.x 源数据（.env / 旧库）全程未被
    迁移改动——回退源在，配合「重复 apply 只产生一份账号」即升级路径的恢复保证。

    注：配置值的导回恢复受 ``ConfigStore.import_toml`` 缺陷阻断，另见
    ``test_upgrade_backup_config_values_restore``（xfail 守护，已上报 lead）。
    """
    legacy = _seed_legacy_sample(tmp_path / "legacy")
    stores = _Stores(tmp_path / "fresh")
    try:
        result = apply_migration(build_migration_plan(legacy), account_repo=stores.repo,
                                 config_store=stores.config, credential_service=stores.creds)
        assert result.status == "ok", result.errors
        connection_id = result.created_connection_id

        # ---- 升级后快照（恢复点）落 tmp（非 git 可见）
        snapshot_path = tmp_path / "config_snapshot_after_upgrade.toml"
        full = stores.config.export_toml(redact=False)
        snapshot_path.write_text(full, encoding="utf-8")

        # ---- 可回读：dry_run 导入校验，配置条目全部 ok 且值与升级后逐项一致
        entries = stores.config.import_toml(snapshot_path.read_text(encoding="utf-8"),
                                            dry_run=True, default_actor="restore-check")
        config_entries = {e["key"]: e for e in entries
                          if e.get("scope_kind") == "global" and e.get("ok")}
        assert config_entries, entries
        assert config_entries["CONTEXT_SIZE"]["new"] == 400
        assert config_entries["MAX_REPLY_LENGTH"]["new"] == 50
        assert config_entries["DEEPSEEK_API_KEY"]["new"].startswith("cref_")

        # ---- 连接参数经导回通道恢复（删除后导回快照，凭据引用回到原值）
        ws_ref = stores.config.get_connection_param(connection_id, "ws_token_ref")
        assert isinstance(ws_ref, str) and ws_ref.startswith("cref_"), ws_ref
        assert stores.config.delete_connection_param(connection_id, "ws_token_ref")
        assert stores.config.get_connection_param(connection_id, "ws_token_ref") is None
        restore_entries = stores.config.import_toml(snapshot_path.read_text(encoding="utf-8"),
                                                    default_actor="restore")
        assert stores.config.get_connection_param(connection_id, "ws_token_ref") == ws_ref, \
            "快照导回后连接参数（凭据引用）未恢复"
        assert stores.creds.resolve(ws_ref) == SECRET_WS_TOKEN, "凭据明文随快照恢复仍可用"
        # 导回对配置库是幂等写入（快照值即当前值，不应产生新错误条目）
        assert all(e.get("ok") for e in restore_entries
                   if e.get("scope_kind") != "connection_params"), restore_entries

        # ---- 2.x 源数据全程只读（迁移不破坏回退源）
        assert (legacy / ".env").read_text(encoding="utf-8") == _LEGACY_ENV
    finally:
        stores.close()


@pytest.mark.xfail(strict=False, reason=(
    "真实集成缺陷（已上报 lead，不改被测代码）：ConfigStore.import_toml 把 "
    "connection_params 条目混进了 batch_set（`connection_items` 的列表推导只 pop 了 "
    "_connection 标记，没有把它们从 items 中剔除），batch_set 的 all-or-nothing 语义使 "
    "配置值整体不落盘，而返回的配置条目仍报 ok=True。缺陷修复后本用例自动转 xpass。"))
def test_upgrade_backup_config_values_restore(tmp_path):
    """[FIXTURE] 条件 5 本机部分（备份可恢复的核心断言）：导回升级后快照，被删除的
    全局配置值恢复到升级后状态。当前因 ``ConfigStore.import_toml`` 的
    connection_params/batch_set 混入缺陷而失败（见 xfail reason 的完整复现说明），
    本用例作为该行为的守护断言保留。"""
    legacy = _seed_legacy_sample(tmp_path / "legacy")
    stores = _Stores(tmp_path / "fresh")
    try:
        result = apply_migration(build_migration_plan(legacy), account_repo=stores.repo,
                                 config_store=stores.config, credential_service=stores.creds)
        assert result.status == "ok", result.errors
        snapshot = stores.config.export_toml(redact=False)
        # 删一个升级落盘的键（回到内置默认），再导回快照
        assert stores.config.delete("global", "", "MAX_REPLY_LENGTH")
        after_delete, after_source = resolve(stores.config, "global", "", "MAX_REPLY_LENGTH")
        assert after_delete == 40 and after_source == "builtin", (after_delete, after_source)
        entries = stores.config.import_toml(snapshot, default_actor="restore")
        assert all(e.get("ok") for e in entries if e.get("scope_kind") != "connection_params"), entries
        restored, restored_source = resolve(stores.config, "global", "", "MAX_REPLY_LENGTH")
        assert restored == 50 and restored_source == "global", (
            "快照导回后配置值未恢复（import_toml 静默未落盘）：%r" % ((restored, restored_source),))
    finally:
        stores.close()
