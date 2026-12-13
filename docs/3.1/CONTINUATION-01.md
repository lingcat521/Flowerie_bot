# 3.1.0 续接 01：交接半成品修复与回归

日期：2026-12-06（UTC）。源码基于上传的 `Flowerie_bot-3.1.0-handoff.zip`，压缩包不含原 Git 历史。本地先建立上传快照提交，再提交本批改动；无远端操作。

## 本批实现 [CODE]

- 笔记可配置保留策略接到生产 MemoryManager：默认关闭、动态读取 ConfigStore、UTC 日/月/年周期、作用域内优先删除 expired、持久化周期防重；配置不合法不会破坏刚写入的记忆。原 TTL 不会自动删除笔记。
- 笔记逐字相等才跳过，先判断重复再修改旧版本，避免提前过期后发现重复。近似文本独立保留，当前上下文与历史接口分开。
- SQLite/PostgreSQL 升级先新增列、再创建属性索引，修复旧库无法启动的问题。真实 SQLite 连续迁移两次保留笔记和 KV；PostgreSQL 没有数据库实机验收。
- 画像不因旧 TTL 自动退出当前事实；同 section 新值将旧值移入历史，同值保留原写入时间。
- 补齐平台页壳的品牌、导航、页脚变量和插件面包屑变量；统一 workspace 资源键前缀。未改 CSS、布局、断点或图形。
- 无翻译上下文时正确格式化导航参数；新增四个 P0 语言的页壳测试。
- 生产路径在新业务关闭时恢复旧账号 AI 回复链；业务启用时仍走原策略校验。模拟网关联调覆盖生产子进程。
- 更新与版本化、字符串 ID、实装会话页不一致的旧测试；保留并加强历史和隔离断言。补回上传包缺失的 `.env_example`（从 Settings 模板生成，无真实凭据）。
- Ruff 清理交接半成品的导入和异常链告警。禁改文件与上传包逐字节一致。

## 实际验证 [FIXTURE]

Python 3.14.10；Go 1.24.4。环境原 `/usr/bin/go` 是其他程序，不能用来证明 Go SDK 通过；复验使用隔离真实 Go 工具链。

命令中的 `PYTHON=/workspace/Flowerie_bot/.venv/bin/python`；Go 路径 `/workspace/flowerie-toolchains/go/bin` 加入 PATH。下述各套有交集，不能相加当总测试数。

| 命令 | 实际结果 | 证据 |
| --- | --- | --- |
| `$PYTHON -m pytest -q -n 2 --ignore=tests/e2e --ignore=tests/test_plugin_runtime.py` | 3780 passed / 118 skipped / 1 xpassed，0 failed，191.07s | verification/final-full.txt |
| `$PYTHON -m pytest -q tests/test_plugin_runtime.py`（独立串行） | 13 passed | verification/runtime.txt |
| `$PYTHON -m pytest -q tests/sdk`（真实 Go） | 47 passed / 30 skipped | verification/sdk-fixed.txt |
| `$PYTHON -m pytest -q -rs tests/e2e` | 6 passed / 17 skipped | verification/e2e.txt；缺 Chromium Playwright 产物、javac、rustc 等原因见日志 |
| 平台/导航/策略/迁移/i18n 等定向回归 | 223 passed | verification/new-regressions.txt |
| 插件 HTTP 页壳/会话/画像/记忆/i18n 页壳回归 | 160 passed | verification/fixed-ui-memory.txt |
| `$PYTHON tests/acceptance_check.py`（独立副本） | 37/37；内含串行全套 3798 passed / 136 skipped / 1 xpassed，0 failed | verification/acceptance.txt |
| Ruff / compileall / diff --check | 通过 | verification/ruff.txt；compileall、diff 检查退出码 0 |
| `check_resources` | P0 四语言 0 error；全量 1104 empty translations | verification/i18n-resource-state.txt |

`verification/baseline.txt` 是接手复现的 13 个失败；其他 intermediate/first 日志是修复过程证据，不代表当前最终状态。

## 仍未完成，不能签收 3.1.0

1. 记忆卡：花语向量记忆仍有独立容量/TTL 策略，未统一到新清理开关；画像历史与 KV 历史暂未接可选清理。WebUI 的清理选项操作路径与跨字段错误展示仍需随 B4 UI 验收。
2. 自动属性提取有边界：不能可靠判断同属性的错别字/近似自由文本分别保留，不承诺把这些情况自动合并成单一版本链；须另定稳定结构化属性协议。
3. 清理采用写入时惰性触发、UTC 日历，错过周期日不补跑。无消息时不主动唤醒。多进程并发清理的事务 CAS 尚未验收。详见 memory-versioning.md。
4. W1 UI/W2/W3、IG、飞书、X 的未完成业务卡仍按原 HANDOFF-STATUS.md 排队。生产旧链兼容修复不代表这些业务已经完成。
5. L3b/L3c/L4/L5/L6 尚未整体交付，16 个语言合计 1104 个空译项。测试正确报告这些空译文不等于翻译通过。
6. U2 三端视觉、真实账号/真实网关发送、PostgreSQL 实机、其余工具链仍待验。没有进行真实外部发送。
7. 版本号与发版文档未提前改成完成状态；无推送、无 Issue/PR。

## 下一步

先完成记忆配置在账号/全局 WebUI 的实际操作闭环，以及 Blossom/画像/KV 保留策略的边界统一；再按原依赖顺序完成 W1 UI → W2 接管并发闸门与恢复。后续业务卡需自带生产入口、失败用例和语言资源，不绕过现有风格约束。
