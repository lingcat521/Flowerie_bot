# B5a 交接：反向 WS 生产装配（MultiAccountWSServer 接入生产生命周期）

- 分支：`feat/3.1.0`；基线 HEAD：`9d78b6d`（本卡在基线上追加提交）
- 卡片边界：B5a 只做反向 WS 接入与双账号回环；「自定义名称可跑标准收发」的
  自定义平台回归与引用/不支持引用的台账属 **B5b 台账卡**，本轮不做。
- 证据等级：双账号回环与共存验收 [FIXTURE]（ReferenceGateway 进程内回环）；
  组合根接线 [CODE]；**真机协议端验收 BLOCKED BY EXTERNAL DEPENDENCY**
  （与 b0d §5.1 同口径登记，需管理员提供 NapCat/Lagrange 等真机网关）。

## 改动文件与符号

| 文件 | 改动 | 纪律核对 |
| --- | --- | --- |
| `src/runtime/ws_multi_production.py` | **新模块（533 行）**：`WSMultiProductionService`、`WSBindTokenService`、`_MultiServerActionRouter`、`_LazyBotParser`、`ws_bind_token_label`、`WS_BIND_TOKEN_PARAM` | ruff 零告警 + `ruff format --check` 通过；≤700 行 |
| `src/runtime/account_assembly.py` | **只加不改**：常量 `STATUS_ASSEMBLED_REVERSE_WS`；`AccountRuntime.reverse_ws_server` 字段；装配器 kwarg `reverse_ws_production`；`_assemble_account` 新增 reverse_ws 分支（注入生产装配器时才走） | 既有签名/语义/`_TRANSPORTS_ASSEMBLED` 全部未动 |
| `main.py` | 组合根接线（4 处）：构造 `_ws_multi_production`（独立端口 + BOT_QQ 单所有者排除）、装配器注入、有 reverse_ws 装配账号时 `start()` + ingress 注册 shutdown + 冲突告警、`web_ui._ws_multi_status` 只读查询函数 | 四选一逻辑、`_overlap_qq`/`_IdleIngress` 未动 |
| `tests/test_ws_multi_production.py` | **新测试（9 用例）** | ruff 零告警；含失败路径用例（1008 拒绝、unbound 缓冲、离线回执、协议非法隔离） |
| `src/transport/ws_multi_account.py` | **未改**（700 行不再加代码） | — |
| `src/plugins/runtime.py` / `requirements*` / `.github/*` / panel.css / 模板 / 渲染器 | **未碰** | — |

## b0d §5.3 八项先决条件逐条落实

1. **端口所有者**：`FLOWERIE_WS_MULTI_PORT`（env 优先，默认 0 自动分配，
   `actual_port` 可读）；与 `WS_PORT` 显式相同时启动告警。存量 `ws_server`
   保留默认 QQ 单一所有者（四选一逻辑不变）；`status()` 一键可查两服务
   共存状态（端口/连接数/账号归属）。`_LazyBotParser` 修复 token 绑定连接
   首帧 bot_qq 缺失（OB11 @bot 判定失效）的边界。
2. **账号绑定数据分流**：`_assemble_account` 新增分支——注入
   `reverse_ws_production` 时 reverse_ws 账号产出
   `STATUS_ASSEMBLED_REVERSE_WS`（`AccountRuntime.reverse_ws_server` 持有
   服务端用于出站）；未注入时维持既有 `skipped_reverse_ws`（回归测试门禁）。
   `_TRANSPORTS_ASSEMBLED` 语义不动。
3. **bind token**：`wsbind:{account_id}:token`（kind 复用既有合法值
   `onebot_token`，未改 credentials.py），ref 落
   `connection_params[ws_bind_token_ref]`；`rotate_token` 现场 resolve →
   轮换即时生效。无 CredentialService 时 resolver=None → 携带
   account/token 的连接按既有语义拒绝（降级测试覆盖）。
   ⚠️ 已知边界：服务端 resolver 签名 `(token)->bool`，令牌为接入级凭据，
   account 参数由服务端信任（身份不符依赖既有冲突告警）；token 明文仅在
   生成/轮换/`current_token` 返回（向导一次性展示用，不进日志）。
4. **parser_factory**：直接复用 `make_account_parser`（协议由首帧探测或
   query `?protocol=`/`?platform=` 指定——传输层既有能力）。
5. **on_event**：`WSMultiProductionService._on_event` 复刻 `_make_on_event`
   的装配侧处理（OB11 `stringify_event_ids` + 绑定身份兜底）后投递 B2 契约层
   `BusinessEventDispatcher.dispatch`（插件总线投递在 B2 层，已验证双账号
   均进 `dispatch_event`）；不走旧 `router_event_handler`（仅作 B2 fallback）。
6. **出站路由**：`AccountScopeSender` 持有 `_MultiServerActionRouter`
   （duck-type `dispatch_action`，不改 `UniversalConnectionManager`）；
   回执走 B3 结构化收据（`AccountSendReceipt`：accepted/failed/unknown，
   双账号回环中验证 accepted + 平台 message_id；离线账号 failed）。
7. **生命周期挂接**：`start()` 起 `run()` 任务并等端口就绪；`shutdown` 挂
   ingress 栈（与 `ws_server.shutdown` 同栈同纪律，连接先于路由停止）；
   `status()` 为 WebUI 面板/向导提供只读查询（`web_ui._ws_multi_status`，
   面板展示属 UI 半边）。
8. **重复连接**：出站归最新连接（传输层既有）；`status()` 暴露
   `unbound_connections` / `buffered_events`（unbound 测试覆盖：只缓冲
   不投递、不落库、不路由、不进插件）。

## 测试（tests/test_ws_multi_production.py，9 passed）

```
$ python -m pytest -q tests/test_ws_multi_production.py
.........  [100%]
9 passed in 2.60s
```

- 双账号回环（OB11 QQ self 反查 + OB12 飞书 token 绑定）：入站 → B2 落库 →
  插件总线 → AccountRouter → AI → 出站回执到达网关 + 结构化收据 accepted
- 单所有者不冲突：默认 QQ 保 `skipped_reverse_ws`、存量 `WebSocketServer`
  与多账号服务并存（端口互异）、事件只被一条链路处理（存量事件只进 stub
  路由、多账号事件只走 B2/AI，无重复消费）
- bind token：无 token/错 token 拒绝 1008；正确 token 路由；轮换后旧 token 失效
- 无凭据服务降级（resolver=None → token 连接被拒，self 绑定仍可用）
- unbound 连接只缓冲不投递且 stats/status 可见
- 离线出站 failed receipt（结构化错误不抛）
- shutdown 无残留监听/连接（可连接性断言）
- 回归门禁：不注入生产装配维持 `skipped_reverse_ws`；协议非法隔离不阻塞

## 回归（全部无新失败）

```
$ python -m pytest -q -n 2 tests/test_universal_connections.py \
      tests/test_account_assembly.py tests/test_business_event_ingress.py \
      tests/test_ws_multi_account.py
50 passed in 15.67s

$ python -m pytest -q -n 2 tests/test_main_lifecycle.py tests/test_blossom_backend_wiring.py
20 passed in 14.14s
```

既有失败（与本卡无关，干净 HEAD 上复现）：`tests/test_app_cli.py::
test_check_relaxed_fallback`（`src.plugins.app_spec` monkeypatch 失配，
B5a 未改 `src/plugins/`）。

## 未验证项（BLOCKED / UNKNOWN）

- **真机反向 WS 验收 BLOCKED BY EXTERNAL DEPENDENCY**：无 NapCat/
  Lagrange 等真机网关；ReferenceGateway 是 [FIXTURE]，不构成真机证据。
- 真机 OB11 网关的 `get_login_info` 探测路径本轮未在生产装配层单独覆盖
  （传输层既有测试 `test_ob11_get_login_info_probe` 覆盖）。
- `FLOWERIE_ws_MULTI_PORT` 在 `Settings`（src/config.py）未登记字段：
  本卡读 `os.environ`（不改 config.py，字段登记属 B4 卡的 schema 范围）。
- 生产 main.py 全链路启动（含 WebUI/插件/真实 .env）未在本卡单独跑通
  （`test_main_lifecycle.py` 覆盖装配分支；真机启动验收留给 W3/I 卡）。

## B5b 台账卡的最小下一步

1. **台账**：把「同平台两个不同实现」「不支持引用时文本可用」两项逐实现登记
   （NapCat / Lagrange / go-cqhttp / onebots…），沿用本卡 `status()` 的
   per-account 字段扩展 impl 维度。
2. **自定义名称平台**：`_seed_reverse(platform_id=自定义)` 的标准收发回归
   （本卡双账号已含 feishu/wechat 平台腿，B5b 补自定义平台名 + 与
   `PlatformRecord` 的联动验证）。
3. **向导接 token 展示**：`WSBindTokenService.current_token` /
   `rotate_token` 接 WebUI 账号/连接向导（一次性明文展示 + 轮换按钮），
   消费本卡提供的 `web_ui._ws_multi_status` 只读查询。
4. **端口配置登记**：协调 B4 把 `FLOWERIE_WS_MULTI_PORT` 登记进
   schema/Settings（与 `FLOWERIE_WEBHOOK_PORT` 同批）。
