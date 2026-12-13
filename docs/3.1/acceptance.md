# 花璃 v3.1.0 验收登记

基线：`feat/3.1.0`，基稿 = `feat/3.0.0@1154192` + 2.19.7 视觉回退包（sha256 `f451c5f379b2b459e2fdf23985ebd1fb4d08d745117e405f853203fc035dce82`，落盘 commit `c4f7372`，本地提交、不推送）。

证据等级：`[CODE]` 读到真实代码 / `[DOC]` 仅文档 / `[FIXTURE]` 模拟链路 / `[INFERENCE]` 推断 / `[UNKNOWN]` 未知。真机项在管理员提供网关/账号前一律标 `BLOCKED BY EXTERNAL DEPENDENCY`（或“模拟通过／真机待验”）。

## 基线测试（交接时实跑）

```
python -m pytest -q tests/test_account_assembly.py tests/test_account_scope.py tests/test_vertical_prototype.py
python -m pytest -q tests/test_universal_connections.py tests/test_implementation_registry.py tests/test_implementation_probe.py
python -m pytest -q tests/test_webui_platform.py tests/test_config_store.py tests/test_config_store_credentials.py tests/test_migration_from_2x.py
python -m pytest -q tests/test_x_api.py tests/test_x_binding.py tests/test_x_poller.py tests/test_x_oauth_invalid.py
```

落基稿当轮实跑（2026-12-05，HEAD c4f7372）：
- 事件/装配/连接/实现登记/配置/迁移批：216 passed
- X 批：79 passed
- WebUI 风格包批（assets/blossom/platform/platform_nav）：120 passed
- ruff 零告警

## 卡片状态表

| 卡 | 状态 | 证据 | 说明 |
| --- | --- | --- | --- |
| B0 基线 | ✅ 完成 | 465 passed | 四路侦察交接 docs/3.1/handoff-b0*.md + 总表 handoff-b0-summary.md |
| B1 收件存储 | ✅ 完成 | 29 passed | business.db 仓储（会话/消息/操作记录三表 + WAL + CAS 认领） |
| B2 事件接入 | ✅ 完成 | 119 passed | 「已处理／交还原路由」契约 + 插件总线投递补齐 + echo 回执 |
| B3 发送后端 | ✅ 完成 | 12 passed | 三态透传（AccountSendReceipt）+ outbox 原子认领 |
| B4 后端 | ✅ 完成 | 19 passed | business.* 键登记 + effective_report + prune 账号隔离 |
| L0 文案盘点 | ✅ 完成 | 120 passed | ~870 键 + 17 份参照快照 |
| L1 资源与格式化 | ✅ 完成 | 116 passed | 纯 stdlib（Babel/msgfmt 缺失且禁加依赖）；占位语言 336 空译文恒报错属 L5 |
| L2 抽屉即时切换 | ✅ 完成 | 14 passed | webui_prefs 键命名空间 subject 隔离 + 旧键 fallback；web_ui.py 456/460 |
| L1 回归修复 | ✅ 完成 | 124 passed | ReDoS 门禁：三条 i18n 正则摊平（commit 06174bb） |
| B3-UI 会话页 | 进行中 | — | b3ui-chats-page |
| L3a 壳层导航迁移 | 进行中 | — | l3a-shell-nav |
| B5a 反向 WS 装配 | 进行中 | — | b5a-reverse-ws |
| B4-UI 账号设置页 | 未开始 | — | 接口已就绪（effective_report_for_account 等） |
| W1/W2 微信 | 未开始 | — | W1 依赖 B2+B4（已齐） |
| B5b 实现台账 | 未开始 | — | — |
| I1/I2/I3 Instagram | 未开始 | — | — |
| F1/F2/F3 飞书 | 未开始 | — | — |
| X1/X2/X3/X4 | 未开始 | — | — |
| U1/U2 WEBui 接线与三端对照 | 未开始 | — | 浏览器不可用 → 视觉待验 |
| L3b/L3c/L4/L5/L6 国际化余组 | 未开始 | — | — |
| R1/R2/R3 发布 | 未开始 | — | 只提交不推送 |

## 已知问题与风险（待裁决/跟踪）

- **transports.py:59-64 根因**：OneBot async 帧在传输层被 `_onebot_response_reader` 压成 `{"ok":False,...}`，B3 在 `_is_async_error` 按错误签名还原 async→unknown（不改共享文件既有行为）。根因修复需维护者裁决：让传输层走 `parse_onebot_response` 三态。
- **web_ui.py 456/460**：L2 已顶到硬门禁边缘，维护者授权本次可至 500（未动用）；后续 UI 卡新增逻辑必须外置。
- **CI 三项绿**需 push 后在 GitHub Actions 确认（等维护者授权）。

## 真机验收（待管理员提供）

- 微信、Instagram、飞书、X 各一条脱敏收发记录：**真机待验**
- 跨网关兼容（≥2 个独立非 NapCat 实现，覆盖 OB11/OB12）：**真机待验**
- 三端视觉对照（390/768/1440px）：本机无浏览器二进制 → **视觉待验**

## 已知约束（沿用 3.0 纪律）

- 不 FAKE PASS；UNKNOWN 不准无证据升级为 SUPPORTED
- 禁改 `src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*`
- ruff 零告警（E/F/W/I/B，line-length 120，py314）；新功能必须带测试
- 行数上限沿用 3.0（web_ui.py ≤460、ai_client.py ≤430、config_service.py ≤700、message_router.py ≤650、webui_assets.py ≤120、新模块 ≤700）
- Web UI 严格 v2.19.7 风格，接线仅限用现有视觉语言表达新业务；任何视觉变更需维护者明确同意
