# Flowerie v4.1.0

> 版本：**4.1.0**（单一版本源 `pyproject.toml`；启动横幅显示 `v4.1.0`）。
> 进度与未完成项见 [PROGRESS.md](PROGRESS.md)。

## 这一期做了什么

在 4.0 的业务工作台之上，补齐「它到底在想什么」：

1. **记忆会变淡**：遗忘曲线 + 冲突裁决（只影响排序，不删除）
2. **回复会先想**：三阶段决策轨迹 + 追问去重；「没回」也记一条
3. **表情会记账**：被回 / 被赞 / 被嫌的权重统计
4. **平台能力**：QQ 群体关系与情绪、IG 粉丝画像、X 话题聚类、飞书多维表格、微信语音与朋友圈能力探测、跨平台素材共享
5. **WebUI**：洞察页六分节 + 媒体库页；**全站文案重写**（清理约 283 处内部术语，加文案门禁测试）
6. **运行时接线**：七处数据入口全部 fail-open
7. **语言**：4 → 12（导航与通用文案 85 条）

## 升级

从 4.0.0 升级无需迁移：新表都是 `CREATE TABLE IF NOT EXISTS`，旧数据（`flowerie_facts` / `flowerie_work` 等）不动。
升级后首次运行 `python main.py`，确认横幅为 `v4.1.0`；在 Web UI 账号工作区可看到新增的「洞察」「媒体库」两页。

## 兼容性

- 旧插件、旧配置、旧数据保持可读；`config_store.db` 键只增不改语义
- 记忆排序变了（按衰减后的分数），但**没有删除任何一条**；用户问「我以前说过」仍能查出
- 表情发送选择可能变化（按房间内反馈权重排序）

## 验证

- 本地：`pytest -n 2` → 4289 passed / 91 skipped / 0 failed；`ruff check .` 全过
- CI：ruff + SDK 矩阵 + Plugin WebUI + 全量 pytest → 4367 passed / 26 skipped
- Acceptance：37 PASS / 0 FAIL
- 架构门禁：`message_router.py` 627 行（上限 650）

## 支持边界（如实登记）

| 项 | 状态 |
|---|---|
| QQ / 微信 / Instagram / 飞书 / X 真机闭环 | **BLOCKED BY EXTERNAL DEPENDENCY**（缺测试账号与网关） |
| PostgreSQL 全量 | 新表走 `Store.transaction()` 口径，但未在真实 PG 上跑过 |
| 12 种语言覆盖 | nav + common 已交付；其余 8 种与其余命名空间（inbox/desk/social…）未交付，门禁报 936 条空译文 |
| 飞书多维表格 | 模块与 transport 工厂就绪，**待凭据装配** |
| 媒体共享 | 库与页面就绪；业务侧自动登记入口未接 |
| QQ 主动聊天 / 空间互动、IG 评论管理、飞书审批 / 日程、X 创作规划 | 未开工 |

## 相关文档

- [PROGRESS.md](PROGRESS.md) — 进度、验证与未完成项
- [Web UI 说明](../features/web-ui.md) — 洞察页 / 媒体库 / 导航
- [4.0 发布说明](../4.0/RELEASE.md) — 上一版
- [CHANGELOG](../../CHANGELOG.md) — 全量变更
