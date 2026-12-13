> 当前版本为 v4.1.0，请先阅读 [4.1 进度与未完成项](docs/4.1/PROGRESS.md)；4.0 的安装与支持范围见 [发布说明](docs/4.0/RELEASE.md)。以下为 3.x 历史交接材料。

> 最新 Bug 修复：[BUGFIX-AUDIT-02.md](docs/3.1/BUGFIX-AUDIT-02.md)。源码已补账号边界、回执并发、事务清理与连续回复回归。

> 续接更新：[CONTINUATION-01.md](docs/3.1/CONTINUATION-01.md)。原交接内容保留；当前完成范围、验证结果与剩余项以续接记录为准。

# 交接说明（给接手开发的模型，先读这个）

这是一份 Flowerie（花璃）v3.1.0 的在途工程快照。**先读下面四个文件，再动手**：

| 顺序 | 文件 | 作用 |
| --- | --- | --- |
| 1 | [`docs/3.1/PLAN-v3.1.0.md`](docs/3.1/PLAN-v3.1.0.md) | **任务原文**：四业务（微信/IG/飞书/X）+ 共享地基 B0-B5 + WebUI 风格硬约束 + 20 语言国际化 + 发布验收 |
| 2 | [`docs/3.1/ACCEPTANCE-CRITERIA.md`](docs/3.1/ACCEPTANCE-CRITERIA.md) | **验收标准**：本地必须全绿的门禁（ruff/compileall/行数/全量 pytest）、绝不 FAKE PASS 纪律、禁改文件、文档同步清单 |
| 3 | [`docs/3.1/HANDOFF-STATUS.md`](docs/3.1/HANDOFF-STATUS.md) | **当前进度盘点**：已提交 12 卡、工作树 3 个半成品（13 个红用例根因）、完全未开工 24 卡、建议接手顺序 |
| 3.5 | [`docs/3.1/TASK-memory-versioning.md`](docs/3.1/TASK-memory-versioning.md) | **记忆系统版本化改造任务书**（维护者追加的产品需求：移除 90% 相似度删减 → 属性版本链 + 冲突过期 + 可配置清理周期） |
| 4 | `docs/3.1/handoff-b0*.md`、`handoff-l1-*.md`、`handoff-l2-*.md`、`handoff-b3-*.md`、`handoff-b5a-*.md` | 各卡侦察/交接详情（含全部 文件:行号 证据） |

## 一分钟了解现状

- 分支 `feat/3.1.0`，基线 commit `a781217`（**该提交在隔离 worktree 实测 3702 passed / 0 failed**，是干净起点）
- 基稿 = `feat/3.0.0@1154192` + 维护者的 2.19.7 视觉回退包（commit `c4f7372`）
- **工作树里有未提交的半成品**（三个子代理中途被宿主挂起留下的）：记忆版本化、B3 会话页、L3a 导航迁移。其中 13 个用例当前是红的 —— 详见 HANDOFF-STATUS §二，先收干净再往下走

## 三条不能破的规矩

1. **不推送远端、不建 Issue/PR**，提交留在本地；真实账号发送等外部动作需维护者授权
2. **Web UI 严格按 v2.19.7 风格**（风格包已落在基稿里），接线只许用既有视觉语言；新增视觉规则必须先问维护者
3. **绝不 FAKE PASS**：BLOCKED 照实写、证据分级 `[CODE]/[DOC]/[FIXTURE]/[MVP]/[INFERENCE]/[UNKNOWN]`、数字给可追溯出处

## 环境

Android/Termux：`/storage/emulated` 挂载为 **noexec**（编译产物放 `$TMPDIR`）；内存 <3GB 时 `pytest` 用 `-n 2`；`tests/test_plugin_runtime.py` 必须单独串行跑；本机无浏览器二进制 → 三端视觉只能记「视觉待验」。
