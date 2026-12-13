# tests/fixtures/reference_gateway —— 参考实现网关夹具（[FIXTURE]）

> ⚠️ **证据等级声明：本夹具仅用于本地回环验收，[FIXTURE]，不是真机协议端。**
> 它的所有行为（动作回执、事件帧、单连接守卫、HTTP 端点）都是人为构造的，
> 与 NapCat / Lagrange / go-cqhttp 等真机的字段形态、时序、quirks **没有对应关系**。
> 真机验收（验收项 1/2 的真机部分）必须等待管理员提供协议端与测试账号
> （design.md §8 外部依赖清单）。任何用本夹具产出的证据都只能标注 `[FIXTURE]`。

## 它解决什么

验收项 2 要求「用没有内置名称的参考实现跑通通用配置，分别验收正向 WS、反向 WS、
Webhook+HTTP」。在真机网关到位之前，`ReferenceGateway` 提供一个**进程内**可启动的
OneBot 参考实现（若干 asyncio 任务，不依赖外部进程），让 `src/transport/transports.py`
的 `WebSocketTransport` / `HTTPTransport`（以及未来的 `implementation_probe`、
`universal_connections`）可以跑完整回环：

- 动作请求 → 回执（`{"action","params","echo"}` → `{"status","retcode","data","echo"}`）
- 事件上报 → 接收（一行 JSON，**无 echo**）
- 未知实现的宽容路径：`impl_name` 默认 `"reference-bridge"`，刻意不在任何内置名单里。

## 用法

```python
from src.transport.transports import HTTPTransport, WebSocketTransport, aiohttp_poster, websockets_connector
from tests.fixtures.reference_gateway import ReferenceGateway

gateway = ReferenceGateway(
    protocol="onebot11",                       # 或 "onebot12"
    impl_name="reference-bridge",              # 刻意不在内置名单里，模拟未知实现
    self_identity={"platform": "qq", "user_id": "100200300"},  # 参数化任意平台/账号
    event_id_mode="stable",                    # "stable"（OB12 带 event_id）| "none"（OB11 无统一 id）
    enable_http=True,                          # 可选：附带 POST /{action} 动作端点
)
await gateway.start()
gateway.actual_port        # 正向 WS 实际端口（listen_port=0 自动分配）
gateway.actual_http_port   # HTTP 动作端点实际端口
```

### 正向 WS（forward_ws）

```python
transport = WebSocketTransport("ws://127.0.0.1:%d" % gateway.actual_port,
                               connector=websockets_connector())
assert await transport.connect()
info = await transport.request("get_version_info")   # → {"ok": True, "data": {"impl_name": ...}}
assert await gateway.wait_for_client()               # 消握手竞态（push 前调）
await gateway.push_event(gateway.make_message_event(
    detail_type="group", group_id=556677, user_id=999111,
    message_segments=[{"type": "text", "data": {"text": "hi"}}], message_id=7001))
event = await transport.receive()                    # → 事件帧（无 echo）
res = await transport.request("send_group_msg", {"group_id": 556677, "message": [...]})
assert gateway.sent_messages[0]["message"] == ...    # 夹具侧记录已发送消息
```

### Webhook + HTTP（http_webhook）

出站动作：`enable_http=True` 后用 HTTPTransport 打 HTTP 动作端点：

```python
poster = aiohttp_poster()
transport = HTTPTransport("http://127.0.0.1:%d" % gateway.actual_http_port, poster=poster)
await transport.connect()
await transport.request("get_version_info")   # POST {base}/get_version_info，体=params
```

入站事件（webhook 方向）：`post_event` 模拟「协议端把上报 POST 到 Flowerie 的 webhook
端点」，配合任意 HTTP 接收端（本地验收用 aiohttp.web 起一个 stand-in）：

```python
await gateway.post_event("http://127.0.0.1:PORT/webhook", event)  # 2xx → True
```

> 缺口说明：**webhook 事件→Flowerie 的真正消费侧**（`universal_connections.py` 的
> http_webhook 端点）属 design.md §4 阶段一交付范围；本夹具只保证「协议端侧」的可投递性，
> 待 universal_connections 落地后可用同一夹具直接闭环。

### 反向 WS（reverse_ws）

```python
server = await websockets.serve(flowerie_side_handler, "127.0.0.1", 0)  # Flowerie 侧 stand-in
port = server.sockets[0].getsockname()[1]
await gateway.connect_reverse("ws://127.0.0.1:%d/" % port)  # 夹具主动连出
await gateway.push_event(...)                                # 事件从这条连接上报
await gateway.disconnect_reverse()
```

> 缺口说明：design.md §4 明确 **reverse_ws 多连接复用**（多个夹具/实现复用同一个
> Flowerie 服务端）在**阶段二**与现有 `ws_server` 一起改造，本夹具的
> `connect_reverse` 当前只验收单连接反向回路。

## 夹具的刻意行为（验收设计）

| 行为 | 说明 |
| :--- | :--- |
| `impl_name="reference-bridge"` | 刻意不在内置名单里，检验实现探测/通用接入对未知实现的宽容与降级 |
| 单连接守卫 | 正向 WS 只接受一条连接；新连接顶替旧连接（模拟 NapCat），记日志且 `connection_count` 可观测 |
| `event_id_mode="stable"\|"none"` | stable：事件带稳定 `event_id`（OB12 风格，验收按 event_id 去重）；none：无统一事件 id（OB11 路径，验收按 message_id 去重） |
| `get_*` 空动作兜底 | 未知的 `get_*` 查询动作回 `ok` + 空 data（模拟部分实现对未知 getter 返空 200） |
| 未定义动作 | 回 `{"status":"failed","retcode":10003,"msg":"unsupported action"}` |
| `sent_messages` / `events_pushed` | 夹具侧的可观测记录，验收出站消息与上报内容 |
| OB12 id 全字符串 | `message_id` / `group_id` / `user_id` / `event_id` 按 design.md §1 保持字符串 |

## 与真机的边界

- **不模拟**：鉴权（不校验 access_token，真机 NapCat 会按 token 关连接）、心跳/超时、
  断线重连时序、消息段的真实形态（段数组原样回显，不做客户端级降级/变形）、
  好友/群列表、媒体资源 url、`get_msg` 等消息历史动作。
- **不做**：任何外部网络 I/O（全部回环在 127.0.0.1 / 进程内）；不依赖外部进程。
- 依赖：`websockets`（正向/反向 WS）、`aiohttp`（HTTP 端点客户端 + webhook 投递），
  均在仓库现有 dev 依赖内。
- 清理：测试里必须 `await gateway.stop()`（幂等），否则 asyncio 服务端会泄漏到事件循环。

## 文件

- `gateway.py`：`ReferenceGateway` 实现（正向 WS 服务端 / 反向 WS 客户端 / HTTP 动作端点 /
  事件构造与推送）。
- 实测入口：`../../test_reference_gateway.py`（11 个用例，覆盖三条接入路径 +
  OB12、event_id 两种策略、单连接守卫、多账号隔离）。
