"""纵向原型集成测试（[FIXTURE] 证据等级）—— design.md §9 第 7 条原型验收脚本。

验收场景（不缩水于设计文档的原文）：
    参考网关 A 扮 QQ 默认账号（OB11 reverse 存量路径：bot 的 ``ws_server`` 反向监听，
    网关 A 用 ``connect_reverse()`` 连入），参考网关 B 扮飞书账号（OB12 forward_ws
    新路径：``AccountRuntimeAssembler`` 装配的 ``UniversalConnection`` 主动连出）→
    两端各发同一文本 → 各自原账号收到回复 → 改飞书账号配置库值重启装配 →
    只有飞书账号用新值 → QQ 侧插件行为不变。

做法与证据等级（design.md §0「绝不 FAKE PASS」）：
    - **进程级真实启动** ``python main.py``（subprocess，cwd=临时目录、env 注入全部
      依赖项），不用 mock/monkeypatch 代替组合根；stdout 落盘便于失败诊断。
    - AI 侧用本机回环的 OpenAI 兼容假服务器（``PROTOTYPE_REPLY_A`` 罐头回复），
      ``DEEPSEEK_API_URL`` 指向它；全程不连真实网络/真实 API（回环 URL 允许空 key）。
    - 账号/连接/绑定/连接参数预先写入临时 ``data/config_store.db``（组合根三库同库）；
      本测试不落任何 secret（连接无 token，``connection_params`` 只含 url）。
    - 证据等级 [FIXTURE]：两端协议端都是 ``tests/fixtures/reference_gateway`` 的
      进程内参考网关，**不是真机协议端**；真机多实现端点验收仍为
      BLOCKED BY EXTERNAL DEPENDENCY（design.md §8 验收项 1/2/3）。

用例：
    1. ``test_dual_endpoint_online_and_reply_roundtrip`` —— 双端在线 + 各自原账号
       收到罐头回复 + QQ 侧仍走 ``message_router``/``ws_server`` 存量路径。
    2. ``test_account_scope_config_isolation`` —— 飞书账号作用域覆盖
       ``DAILY_AI_CALL_BUDGET=1`` → 重启子进程 → 飞书第二条消息被**账号级预算**拦截
       （可观察行为：不再回复 + 子进程日志含 ``budget_rejected account=...``），
       QQ 侧连续两条消息照常回复（行为不变）。配置隔离的可观察行为落地证据
       = 预算闸门按账号作用域取值；另附解析路径直接断言（账号覆盖值 vs 全局默认值）
       作为补充证据（非降级条款——主证据已是行为级）。

运行约束：本机内存 <3GB，pytest **不要 -n**；单跑
``python -m pytest tests/test_vertical_prototype.py -q`` 必须通过（单测超时按
120s 级给足，main.py 启动含服务装配）。
"""

import asyncio
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from src.config_store.resolution import resolve
from src.config_store.store import ConfigStore
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord, PlatformRecord
from src.repositories.account_repository import AccountRepository
from tests.fixtures.reference_gateway import ReferenceGateway

# ---------------------------------------------------------------- 常量
REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_PY = REPO_ROOT / "main.py"

BOT_QQ = 100200300                      # 网关 A 自报的 QQ 机器人账号（OB11 self_id）
QQ_GROUP = 200000001                    # 网关 A 上报的群号（int，OB11 真实形态）
QQ_USER_A, QQ_USER_B = 1110001, 1110002
FEISHU_BOT_EXT_ID = "90001"             # 网关 B 自报的飞书机器人外部 ID（不透明字符串）
FEISHU_GROUP = "feishu_group_1"
FEISHU_USER_A, FEISHU_USER_B = "fs_user_a", "fs_user_b"
FEISHU_ACCOUNT_ID = "acc_feishu_vp"
FEISHU_CONN_ID = "conn_feishu_vp"
FEISHU_BINDING_ID = "bind_feishu_vp"
PROTOTYPE_TEXT = "VERTICAL_PROTOTYPE 双端同发的一条文本"   # 两端同发的消息正文
CANNED_REPLY = "PROTOTYPE_REPLY_A"      # 假 LLM 的罐头回复（也是回复内容标记）
# 差异化尾巴：单词首字母/字符集合互不相同，拉开 is_duplicate_reply 的字符集距离
_REPLY_TAIL = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot",
               "golf", "hotel", "india", "juliet")

STARTUP_TIMEOUT = 120.0                 # main.py 启动（含装配/插件扫描）给足
ROUNDTRIP_TIMEOUT = 60.0
ABSENCE_TIMEOUT = 12.0                  # 「不该有回复」的观察窗


# ---------------------------------------------------------------- 假 LLM（OpenAI 兼容回环服务器）
class _FakeLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - http.server 约定的方法名
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        model = "unknown"
        try:
            payload = json.loads(body) if body else {}
            if isinstance(payload, dict):
                model = str(payload.get("model") or "unknown")
        except ValueError:
            pass
        self.server.requests.append({"model": model, "path": self.path})  # 只记录非敏感元数据
        # 罐头回复带自增序号 + 差异化单词尾巴：QQ 侧连发两条消息时 reply_dispatch 的
        # is_duplicate_reply 按**字符集合**重叠（≥90%）抑制「相同回复」（花璃防复读
        # 设计，见 src/core/context_manager.py:is_duplicate_reply）——纯数字序号
        # （_002 vs _003）字符集重叠仍 ≥90% 会被误抑制，故用不同单词尾巴拉开差异，
        # 让「QQ 侧行为不变」断言测的是路由/预算隔离，而不是误测防复读。
        seq = next(self.server.reply_counter)
        content = "%s %s%d" % (CANNED_REPLY, _REPLY_TAIL[seq % len(_REPLY_TAIL)], seq)
        response = json.dumps({
            "id": "chatcmpl-vertical-prototype",
            "object": "chat.completion",
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - 不污染 pytest 输出
        return


class FakeLLMServer:
    """本机回环的 OpenAI chat/completions 兼容服务器（daemon 线程，端口 0 自动分配）。

    只接受 POST，回带序号的罐头内容（同会话连发时内容不同，避免触发防复读抑制）；
    **不联网、不鉴权、不记录请求体**（只记 model/path）。
    """

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeLLMHandler)
        self._server.requests: List[Dict[str, str]] = []  # type: ignore[assignment]
        self._server.reply_counter = itertools.count()
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]  # type: ignore[no-any-return]

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/v1/chat/completions" % self.port

    @property
    def requests(self) -> List[Dict[str, str]]:
        return self._server.requests

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# ---------------------------------------------------------------- main.py 子进程
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class BotProcess:
    """真实启动 ``python main.py``（cwd=临时目录），stdout 落盘、try/finally 可靠清理。

    失败诊断：``wait_ready()`` 超时或断言失败时把日志尾部拼进报错信息。
    """

    def __init__(self, home: Path, env: Dict[str, str]) -> None:
        self.home = home
        self.env = env
        self.log_path = home / "bot_stdout.log"
        self.proc: Optional[subprocess.Popen] = None
        self._log_file = None

    def start(self) -> None:
        self._log_file = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(MAIN_PY)],
            cwd=str(self.home),
            env=self.env,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )

    def wait_ready(self, markers: List[str], timeout: float = STARTUP_TIMEOUT) -> None:
        """轮询 stdout 日志，直到全部 marker 出现（或子进程早退/超时）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise AssertionError(
                    "main.py 子进程提前退出（exit=%s），日志尾部：\n%s"
                    % (self.proc.returncode, self.tail(50)))
            text = self.read_log()
            if all(marker in text for marker in markers):
                return
            time.sleep(0.2)
        raise AssertionError(
            "main.py 启动超时（等待 marker %r），日志尾部：\n%s" % (markers, self.tail(60)))

    def read_log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def wait_log(self, marker: str, timeout: float = ROUNDTRIP_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker in self.read_log():
                return True
            time.sleep(0.2)
        return False

    def tail(self, lines: int = 40) -> str:
        text = self.read_log().splitlines()
        return "\n".join(text[-lines:])

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # 兜底：绝不让清理卡住测试
                pass
        finally:
            if self._log_file is not None:
                self._log_file.close()
            self.proc = None


# ---------------------------------------------------------------- 临时数据目录种子
def seed_feishu_account(home: Path, ws_url: str) -> None:
    """在临时 ``data/config_store.db`` 预建飞书账号链（组合根三库同库）。

    platform=feishu + account(active) + connection(forward_ws/onebot12)
    + binding(both, self_identity=飞书机器人外部 ID) + 连接参数 url。
    敏感值不明文入库：本场景连接无 token，connection_params 只写 url。
    """
    data_dir = home / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    store_db = str(data_dir / "config_store.db")
    repo = AccountRepository(store_db)
    store = ConfigStore(store_db)
    try:
        now = time.time()
        repo.upsert_platform(PlatformRecord(
            platform_id="feishu", display_name="飞书", icon="", kind="onebot", built_in=True))
        repo.upsert(AccountRecord(
            account_id=FEISHU_ACCOUNT_ID, platform_id="feishu",
            display_name="飞书官方账号", account_type="", status="active",
            note="vertical-prototype", created_at=now, updated_at=now))
        repo.upsert_connection(ConnectionRecord(
            connection_id=FEISHU_CONN_ID, transport="forward_ws", protocol="onebot12",
            impl_hint="reference-bridge", label="原型验收-飞书", status="offline",
            created_at=now, updated_at=now))
        repo.upsert_binding(AccountBinding(
            binding_id=FEISHU_BINDING_ID, account_id=FEISHU_ACCOUNT_ID,
            connection_id=FEISHU_CONN_ID, role="both",
            self_identity={"platform": "feishu", "user_id": FEISHU_BOT_EXT_ID}))
        store.set_connection_param(FEISHU_CONN_ID, "url", ws_url)
    finally:
        repo.close()
        store.close()


def set_connection_url(home: Path, ws_url: str) -> None:
    """重启前更新连接参数（新网关端口）——管理员改连接地址的合法路径。"""
    store_db = str(home / "data" / "config_store.db")
    store = ConfigStore(store_db)
    try:
        store.set_connection_param(FEISHU_CONN_ID, "url", ws_url)
    finally:
        store.close()


def build_env(home: Path, *, ws_port: int, llm_url: str) -> Dict[str, str]:
    env = os.environ.copy()
    env.update({
        "PYTHONUNBUFFERED": "1",
        "BOT_QQ": str(BOT_QQ),
        "WS_HOST": "127.0.0.1",
        "WS_PORT": str(ws_port),
        # 回环假 LLM：空 key 合法（AI_ALLOW_LOOPBACK_NO_KEY 默认 True，validate_config 放行）
        "DEEPSEEK_API_URL": llm_url,
        "DEEPSEEK_API_KEY": "",
        "AI_ALLOW_LOOPBACK_NO_KEY": "true",
        "WEB_UI_ENABLED": "false",
        "FLOWERIE_MIGRATE_3X": "manual",   # 跳过自动迁移：2.x 无数据，飞书账号由本测试直接入库
        "SETTINGS_DB_PATH": str(home / "data" / "settings.db"),
        "LOG_LEVEL": "INFO",
        "LOG_FORMAT": "text",
        "PROACTIVE_CHAT_ENABLED": "false",  # 原型验收只要确定性的召唤回复，排除自发接话噪声
    })
    return env


# ---------------------------------------------------------------- 消息与断言助手
def _qq_event(gateway: ReferenceGateway, *, group_id: int, user_id: int, text: str) -> Dict:
    segments = [
        {"type": "at", "data": {"qq": str(BOT_QQ)}},   # @bot → OB11 召唤
        {"type": "text", "data": {"text": text}},
    ]
    return gateway.make_message_event(
        detail_type="group", group_id=group_id, user_id=user_id, message_segments=segments)


def _feishu_event(gateway: ReferenceGateway, *, group_id: str, user_id: str, text: str) -> Dict:
    segments = [
        {"type": "mention", "data": {"user_id": FEISHU_BOT_EXT_ID}},   # @bot → OB12 召唤
        {"type": "text", "data": {"text": text}},
    ]
    return gateway.make_message_event(
        detail_type="group", group_id=group_id, user_id=user_id, message_segments=segments)


def _dump(entry: Dict) -> str:
    return json.dumps(entry, ensure_ascii=False)


async def wait_for_send(gateway: ReferenceGateway, *, contains: str,
                        timeout: float = ROUNDTRIP_TIMEOUT,
                        since: Optional[int] = 0) -> Optional[Dict]:
    """等网关 ``sent_messages`` 出现含 ``contains`` 的动作记录；超时返回 None。

    ``since``：只扫描 ``sent_messages[since:]``（默认从头）。重启后的断言必须传
    重启前的列表长度，否则会立刻匹配到旧回复——历史条目已被前面的基线断言用过，
    不应再算数。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in gateway.sent_messages[since:]:
            if contains in _dump(entry):
                return entry
        await asyncio.sleep(0.1)
    return None


# ---------------------------------------------------------------- 用例 1：双端在线 + 各回各账号
@pytest.mark.asyncio
async def test_dual_endpoint_online_and_reply_roundtrip(tmp_path):
    """[FIXTURE] QQ 默认账号（OB11 reverse 存量路径）与飞书账号（OB12 forward_ws 新路径）
    同时在线；两端各发同一文本，各自**原账号**收到罐头回复，且 QQ 侧仍走
    ``message_router`` + ``ws_server`` 存量路径（日志可证、插件链路零改动）。"""
    home = tmp_path / "home"
    home.mkdir()
    ws_port = _free_port()

    llm = FakeLLMServer()
    llm.start()
    # 网关 A：OB11 参考实现，扮 NapCat 反向连入 bot 的 ws_server（存量路径）
    gateway_a = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": str(BOT_QQ)},
        event_id_mode="none")   # OB11 无统一事件 ID（真实形态）
    # 网关 B：OB12 参考实现，正向 WS 服务端等飞书账号的 UniversalConnection 连出（新路径）
    gateway_b = ReferenceGateway(
        protocol="onebot12", impl_name="reference-bridge",
        self_identity={"platform": "feishu", "user_id": FEISHU_BOT_EXT_ID},
        event_id_mode="stable")
    await gateway_b.start()
    seed_feishu_account(home, "ws://127.0.0.1:%d" % gateway_b.actual_port)

    bot = BotProcess(home, build_env(home, ws_port=ws_port, llm_url=llm.url))
    try:
        bot.start()
        # 就绪判据：QQ 存量 ws_server 已起 + 飞书账号经 3.0 装配上线
        bot.wait_ready([
            "WebSocket server started",                              # 存量 ws_server（reverse 监听）
            "account_connecting account=%s platform=feishu" % FEISHU_ACCOUNT_ID,  # 3.0 装配已发起连接（在线状态以 wait_for_client 为准）
        ])
        assert await gateway_b.wait_for_client(timeout=30.0), \
            "飞书账号的 UniversalConnection 未连入网关 B\n%s" % bot.tail(40)
        await gateway_a.connect_reverse("ws://127.0.0.1:%d" % ws_port)

        # 两端各发同一文本（@bot，过召唤/冷却闸门）
        await gateway_a.push_event(_qq_event(
            gateway_a, group_id=QQ_GROUP, user_id=QQ_USER_A, text=PROTOTYPE_TEXT))
        await gateway_b.push_event(_feishu_event(
            gateway_b, group_id=FEISHU_GROUP, user_id=FEISHU_USER_A, text=PROTOTYPE_TEXT))

        # ---- 各自原账号收到回复 ----
        reply_a = await wait_for_send(gateway_a, contains=CANNED_REPLY)
        assert reply_a is not None, (
            "网关 A（QQ 侧）未收到回复。\ngateway_a.sent_messages=%s\n日志尾部：\n%s"
            % (_dump(gateway_a.sent_messages), bot.tail(60)))
        assert reply_a["action"] in ("send_group_msg", "send_private_msg"), reply_a
        assert reply_a["group_id"] == QQ_GROUP, "QQ 回复必须回到 A 的群：%r" % reply_a

        reply_b = await wait_for_send(gateway_b, contains=CANNED_REPLY)
        assert reply_b is not None, (
            "网关 B（飞书侧）未收到回复。\ngateway_b.sent_messages=%s\n日志尾部：\n%s"
            % (_dump(gateway_b.sent_messages), bot.tail(60)))
        assert reply_b["action"] == "send_message", "OB12 出站动作应为 send_message：%r" % reply_b
        assert reply_b["group_id"] == FEISHU_GROUP, "飞书回复必须回到 B 的群：%r" % reply_b

        # ---- 不串号：A 不收 OB12 动作、B 不收 OB11 动作 ----
        assert not any(e["action"] == "send_message" for e in gateway_a.sent_messages), \
            "QQ 侧网关收到了 OB12 动作（串号）：%s" % _dump(gateway_a.sent_messages)
        assert not any(e["action"] in ("send_group_msg", "send_private_msg")
                       for e in gateway_b.sent_messages), \
            "飞书侧网关收到了 OB11 动作（串号）：%s" % _dump(gateway_b.sent_messages)

        # ---- QQ 插件路径不变：日志可证存量链路（ws_server 入站 + message_router 处理）----
        log = bot.read_log()
        assert "WebSocket server started" in log, "存量 ws_server 未启动\n%s" % bot.tail(40)
        assert "ws_event post_type=message" in log, "QQ 事件未走 ws_server → message_router\n%s" % bot.tail(40)
        assert "message_received group=%s" % QQ_GROUP in log, \
            "QQ 侧 message_router 未处理消息\n%s" % bot.tail(40)
        assert "reply_sent account=%s" % FEISHU_ACCOUNT_ID in log, \
            "飞书侧未走 AccountRouter 出站记账\n%s" % bot.tail(40)

        # ---- 两端回复都来自同一个回环假 LLM（内容一致 = 罐头标记）----
        assert len(llm.requests) >= 2, "假 LLM 至少被两端各调一次：%r" % llm.requests
    finally:
        bot.stop()
        await gateway_a.stop()
        await gateway_b.stop()
        llm.stop()


# ---------------------------------------------------------------- 用例 2：账号配置隔离
@pytest.mark.asyncio
async def test_account_scope_config_isolation(tmp_path):
    """[FIXTURE] 配置隔离：飞书账号作用域覆盖 ``DAILY_AI_CALL_BUDGET=1`` 后重启子进程，
    只有飞书账号用新值（第二条消息被**账号级预算**拦截：无回复 + 日志
    ``budget_rejected account=...``），QQ 侧连续两条消息照常回复（行为不变）。

    可观察证据（行为级，非降级）：
    - 飞书第一条消息：预算计数 1 ≤ 1 → 回复；
    - 飞书第二条消息（换发起者绕开用户级限速）：账号预算计数 2 > 1 → 拒绝、不出站；
    - QQ 侧两条消息（同样换发起者）：走存量 BudgetManager（env 全局默认 1000），均回复。
    补充证据：解析路径读取——飞书账号作用域取到覆盖值 1（source=account），全局仍为
    内置默认 1000（source=builtin），即覆盖只在账号作用域生效、不污染全局。
    """
    home = tmp_path / "home"
    home.mkdir()
    ws_port = _free_port()

    llm = FakeLLMServer()
    llm.start()
    gateway_a = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": str(BOT_QQ)},
        event_id_mode="none")
    gateway_b = ReferenceGateway(
        protocol="onebot12", impl_name="reference-bridge",
        self_identity={"platform": "feishu", "user_id": FEISHU_BOT_EXT_ID},
        event_id_mode="stable")
    await gateway_b.start()
    seed_feishu_account(home, "ws://127.0.0.1:%d" % gateway_b.actual_port)

    bot = BotProcess(home, build_env(home, ws_port=ws_port, llm_url=llm.url))
    try:
        # ---- 第一次启动：基线——两端都正常回复 ----
        bot.start()
        bot.wait_ready([
            "WebSocket server started",
            "account_connecting account=%s platform=feishu" % FEISHU_ACCOUNT_ID,
        ])
        assert await gateway_b.wait_for_client(timeout=30.0), "飞书连接未就绪\n%s" % bot.tail(40)
        await gateway_a.connect_reverse("ws://127.0.0.1:%d" % ws_port)
        await gateway_a.push_event(_qq_event(
            gateway_a, group_id=QQ_GROUP, user_id=QQ_USER_A, text=PROTOTYPE_TEXT))
        await gateway_b.push_event(_feishu_event(
            gateway_b, group_id=FEISHU_GROUP, user_id=FEISHU_USER_A, text=PROTOTYPE_TEXT))
        assert await wait_for_send(gateway_a, contains=CANNED_REPLY) is not None, \
            "基线：QQ 侧应回复\n%s" % bot.tail(60)
        assert await wait_for_send(gateway_b, contains=CANNED_REPLY) is not None, \
            "基线：飞书侧应回复\n%s" % bot.tail(60)
        baseline_qq_replies = len(gateway_a.sent_messages)
        baseline_feishu_replies = len(gateway_b.sent_messages)
        bot.stop()

        # ---- 写飞书账号作用域覆盖（设计文档「面板改该账号设置只影响它」）----
        store_db = str(home / "data" / "config_store.db")
        store = ConfigStore(store_db)
        try:
            store.set("account", FEISHU_ACCOUNT_ID, "DAILY_AI_CALL_BUDGET", 1,
                      actor="vertical-prototype-test")
        finally:
            store.close()

        # ---- 重启：新网关端口，连接参数同步更新（管理员改连接地址的合法路径）----
        await gateway_b.stop()
        await gateway_b.start()
        set_connection_url(home, "ws://127.0.0.1:%d" % gateway_b.actual_port)
        bot2 = BotProcess(home, build_env(home, ws_port=ws_port, llm_url=llm.url))
        try:
            bot2.start()
            bot2.wait_ready([
                "WebSocket server started",
                "account_connecting account=%s platform=feishu" % FEISHU_ACCOUNT_ID,
            ])
            assert await gateway_b.wait_for_client(timeout=30.0), "重启后飞书连接未就绪\n%s" % bot2.tail(40)
            await gateway_a.connect_reverse("ws://127.0.0.1:%d" % ws_port)

            # ---- 只有飞书账号用新值：账号级预算闸门 ----
            await gateway_b.push_event(_feishu_event(
                gateway_b, group_id=FEISHU_GROUP, user_id=FEISHU_USER_A, text=PROTOTYPE_TEXT))
            assert await wait_for_send(gateway_b, contains=CANNED_REPLY,
                                       since=baseline_feishu_replies) is not None, \
                "飞书第一条消息（预算 1/1）应回复\n%s" % bot2.tail(60)
            await gateway_b.push_event(_feishu_event(
                gateway_b, group_id=FEISHU_GROUP, user_id=FEISHU_USER_B, text=PROTOTYPE_TEXT))
            await asyncio.sleep(ABSENCE_TIMEOUT)   # 观察窗：预算拒绝是同步闸门，不应有任何出站
            feishu_after = [e for e in gateway_b.sent_messages[baseline_feishu_replies:]]
            assert len(feishu_after) == 1, (
                "飞书第二条消息应被账号级预算拦截（无新动作），实际收到：%s\n日志尾部：\n%s"
                % (_dump(feishu_after), bot2.tail(60)))
            assert bot2.wait_log(
                "budget_rejected account=%s" % FEISHU_ACCOUNT_ID, timeout=5.0), \
                "子进程日志缺少 budget_rejected（账号级预算拒绝证据）\n%s" % bot2.tail(60)

            # ---- QQ 侧行为不变：连续两条消息照常回复（env 全局预算，未受账号覆盖影响）----
            # 顺序「推一条 → 等该条的新回复」：两条消息是一次性推的话，wait_for_send
            # 无法区分新旧回复（sent_messages 只增不弹出），第二条断言会空转匹配到第一条。
            await gateway_a.push_event(_qq_event(
                gateway_a, group_id=QQ_GROUP, user_id=QQ_USER_A, text=PROTOTYPE_TEXT))
            assert await wait_for_send(gateway_a, contains=CANNED_REPLY,
                                       since=baseline_qq_replies) is not None, \
                "QQ 侧重启后第一条应照常回复\n%s" % bot2.tail(60)
            qq_first_idx = len(gateway_a.sent_messages)
            await gateway_a.push_event(_qq_event(
                gateway_a, group_id=QQ_GROUP, user_id=QQ_USER_B, text=PROTOTYPE_TEXT))
            assert await wait_for_send(gateway_a, contains=CANNED_REPLY,
                                       since=qq_first_idx) is not None, \
                "QQ 侧重启后第二条应照常回复（行为不变）\n%s" % bot2.tail(60)
            qq_after = gateway_a.sent_messages[baseline_qq_replies:]
            assert len(qq_after) >= 2, (
                "QQ 侧重启后应有两条回复，实际：%s\n日志尾部：\n%s"
                % (_dump(qq_after), bot2.tail(80)))
            # QQ 侧日志无账号级预算拒绝（budget_rejected 只属于飞书账号作用域）
            assert ("budget_rejected account=%s" % FEISHU_ACCOUNT_ID) in bot2.read_log()
            qq_rejected = [line for line in bot2.read_log().splitlines()
                           if "budget_rejected" in line and "group=%s" % QQ_GROUP in line]
            assert not qq_rejected, "QQ 侧出现预算拒绝（不应受账号覆盖影响）：%s" % qq_rejected

            # ---- 补充证据：解析路径——账号覆盖值 vs 全局默认 ----
            store = ConfigStore(store_db)
            try:
                value, source = resolve(
                    store, "account", FEISHU_ACCOUNT_ID, "DAILY_AI_CALL_BUDGET",
                    platform_id="feishu")
                assert value == 1 and source.startswith("account:"), (value, source)
                global_value, global_source = resolve(store, "global", "", "DAILY_AI_CALL_BUDGET")
                assert global_value == 1000 and global_source == "builtin", \
                    (global_value, global_source)
            finally:
                store.close()
        finally:
            bot2.stop()
    finally:
        await gateway_a.stop()
        await gateway_b.stop()
        llm.stop()
