# Flowerie 3.0.0 升级指南（2.19.7 → 3.0.0）

> 面向管理员的可执行清单。每一步都给出核对命令或核对点；全部通过即可完成升级。
> 验收证据等级与已知缺口以 [acceptance.md](acceptance.md) 为准，本文不重写、不删缺口。

## 0. 升级前必读：自动迁移会做什么

3.0 首次启动且检测到 2.x 数据布局（旧 `settings.db` 存在且配置库无 3.0.0 迁移记录）时，迁移模块
（`src/migration/from_2x.py`，验收 `[FIXTURE]`：`tests/test_migration_from_2x.py` 构造样本逐项比对 + 幂等重跑）
会在**一次事务**内完成下表动作，并在 `config_store.db` 的 `migration_state` 表写入 3.0.0 完成标记：

| 2.19.7 资料 | 3.0.0 去向 | 核对方式 |
| --- | --- | --- |
| `.env` 手工编辑值 + `settings.db` 待同步项 + `app_config` | `data/config_store.db` 的 `config_values`（全局作用域），类型经注册表校验 | 启动日志 `3.0 迁移：status=ok items=N`；`WebUI → 系统 → 配置` 逐项核对 |
| `BOT_QQ` | 自动建立**默认 QQ 账号**（一条 `AccountRecord`，备注「2.19.7 → 3.0.0 迁移产生的默认 QQ 账号」） | 日志 `account=acc_xxxxxxxx`；QQ 收发回归（第 4 步） |
| `QQ_PROTOCOL` / `CLIENT_PROFILE` / `NAPCAT_*` / `MILKY_*` / `WS_TOKEN` / `HTTP_API_BASE` / `SEND_VIA_WS` | 默认 QQ 账号绑定的**连接记录** + `connection_params`（连接作用域，不参与配置继承） | WebUI 账号页连接状态 |
| 一切 `_KEY` / `_TOKEN` / `_PASSWORD` 后缀的 secret（如 `DEEPSEEK_API_KEY`、`NAPCAT_ACCESS_TOKEN`、`MILKY_ACCESS_TOKEN`、`WS_TOKEN`） | **只进凭据引用**：`credential_refs` 表 + 凭据库（`keyring` 可用时用系统钥匙串，否则 `FileVaultBackend` 落 0600 JSON）；配置库里只存 `ref_id` | 导出/日志/插件上下文只见「已配置」，不见明文 |
| 人格 / 群知识 / 私聊记忆 / 插件 KV（`plugin_kv`） | 绑回默认 QQ 账号的作用域；归属无法确定的数据归 `unclaimed` 账号 | QQ 侧人格/记忆行为不变（回归） |
| 未登记的未知键 | 原文件保留，迁移日志登记 `keep_unknown`，界面脱敏列出 | 日志 `skipped=M` 逐项可查 |

迁移是**幂等**的：已存在 3.0.0 记录 → `already_migrated`；无 2.x 数据 → `no_2x_data` 空迁移跳过。
事务中途异常会显式回滚本次新增的连接参数、身份记录与凭据引用，不留半成品；
即使迁移整体失败，也只记日志、**不阻断 2.x 主链路启动**。

> **延后迁移**：设置环境变量 `FLOWERIE_MIGRATE_3X=manual` 可跳过自动迁移，延后到 Web UI 手动执行
> （正式确认入口属阶段四）。延后期间按 2.x 兼容主链路运行，配置库不写入。

## 1. 第 1 步：备份（必做）

迁移前留存原 `.env`、一致性数据库备份和必要的原始配置文件（提案 §5 要求）。最小备份清单：

| 备份对象 | 路径 | 说明 |
| --- | --- | --- |
| 环境配置 | `.env` | 手工编辑值与 secret 的原始来源 |
| 配置与插件 KV 库 | `data/settings.db`（+ `-wal` / `-shm`） | 待同步项、`app_config`、`plugin_kv` |
| 插件数据 | `data/storage/`、`data/config.json`、插件自建数据文件 | 托管迁移盘点对象（提案 §6.4） |
| 业务数据库 | `data/memory.db`、`knowledge.db`、`stickers.db`、`context_backup.db`、`data/audit.log` | 记忆 / 知识 / 表情 / 上下文 / 审计 |
| WebUI 资源 | `webui/` 混放的发布资源与上传文件 | 升级前后目录比对用 |
| 代码版本 | `git rev-parse HEAD` 记录当前提交 | 回退定位用 |

核对命令（在仓库根目录执行，备份到仓库**外**的目录）：

```bash
git rev-parse HEAD                                   # 记录当前提交（基线 11a8932 为 v2.19.7）
cp -a .env /path/to/backup-flowerie-3.0/             # 环境配置
cp -a data /path/to/backup-flowerie-3.0/data-pre     # 整个数据目录（含 WAL/SHM，最省心）
tar czf /path/to/backup-flowerie-3.0/webui.tgz webui # WebUI 资源
```

✅ 核对：`ls /path/to/backup-flowerie-3.0/` 至少含 `.env`、`data-pre/`；`du -sh` 与现网 data 目录同量级。

## 2. 第 2 步（推荐）：用备份预演迁移

迁移可以先用**副本**预演，不影响现网（迁移预览读取旧版本实际有效值，区分 `app_config`、待同步 DB 值、
手工编辑与默认值）：

```bash
export FLOWERIE_DATA_DIR=/path/to/backup-flowerie-3.0/data-pre   # 指向副本
python main.py                                    # 看日志后立即退出（Ctrl+C）
unset FLOWERIE_DATA_DIR
```

✅ 核对日志关键字：
- `3.0 迁移：status=ok account=acc_... items=... skipped=...` —— 迁移成功；
- 二次启动出现 `already_migrated` —— 幂等成立；
- 迁移失败时出现 `3.0 迁移异常（已跳过；2.x 主链路继续启动）` —— 不阻断，按第 5 步处理。

预演副本请复制自第 1 步备份，**不要**让现网目录被预演写入（预演也会在副本里建 `config_store.db`）。

## 3. 第 3 步：执行升级

```bash
git pull origin feat/3.0.0          # 或解包 3.0.0 发行包
pip install -r requirements.txt     # 更新依赖（httpx 等既有依赖；keyring 为可选导入，缺失时回落 FileVault）
python main.py
```

默认 `FLOWERIE_MIGRATE_3X=auto`：检测到 2.x 布局即执行迁移。启动横幅应显示 `Flowerie · 花璃   v3.0.0`
（单一版本源为 `pyproject.toml`，由 `tests/test_banner.py::test_app_version_reads_pyproject` 守卫）。

✅ 核对：
- 横幅 `v3.0.0`；
- 日志 `3.0 迁移：status=ok ...`（首次）或 `already_migrated`（之后）；
- `data/config_store.db` 生成（与 `settings.db` 同目录）。

## 4. 第 4 步：升级后核对清单

| # | 核对项 | 方法 | 期望 |
| --- | --- | --- | --- |
| 1 | QQ 主链路回归 | 群里 @ 机器人发一条文本 | 原账号收到回复；v1 插件行为不变 |
| 2 | 迁移回归（样机） | `python -m pytest tests/test_migration_from_2x.py -q` | 全绿（`[FIXTURE]` 构造样本） |
| 3 | 版本守卫 | `python -m pytest tests/test_banner.py -q` | 全绿；含 `v3.0.0` 断言 |
| 4 | 配置可编辑 | WebUI 登录 → 系统配置页改一个非重启项并保存 | 配置库写入生效；`.env` 不再被写回 |
| 5 | 脱敏导出 | 配置库导出 TOML | 无任何明文 token/key |
| 6 | 横幅与日志 | 启动屏 / `logs/` | 版本 v3.0.0；日志无 `config_persisted_apply_failed` 刷屏 |

完整回归（可选，约 5 分钟 + 串行项）：

```bash
python -m pytest tests/ -n 2 --ignore=tests/e2e -q      # Termux 内存 <3GB 用 -n 2
python -m pytest tests/test_plugin_runtime.py -q        # 并行下超时判定不准，单独串行
ruff check .                                            # 零告警
python tools/gen_config_reference.py --check            # 配置库文档与 schema 一致
```

## 5. 回退路径

**回退到 2.19.7**：

1. 停机（`Ctrl+C`，等待退出 exit 0）；
2. 恢复迁移前备份：`cp -a /path/to/backup-flowerie-3.0/data-pre/. data/` 与 `.env`；
3. `git checkout 11a8932`（v2.19.7 基线提交）或对应 tag，启动。

回退**不自动带走**迁移后新增的数据。提案 §5 要求：「回退到 2.x 可恢复迁移前备份，同时保留迁移后新增
数据的导出副本」——回退前请先在 3.0 侧执行**脱敏 TOML 导出**另存（凭据只出引用与状态，新机器需重新
授权或恢复凭据库），再执行上面 3 步。

**数据恢复须明确选择原部署**：从备份/导出恢复时由管理员显式指定来源，系统不猜测、不自动合并。
已发到 QQ 的消息记入操作记录，恢复时不自动重发。

## 6. 行为变化（管理员须知）

- **日常编辑改在配置库**：`.env` 写回路径与「按 `.env` 修改时间回写的待同步队列」退出运行；显式受
  部署环境管理的 5 键（`FLOWERIE_DATA_DIR`、`WS_HOST`、`WS_PORT`、`LOG_LEVEL`、`LOG_FORMAT`）在面板
  标为「由启动环境管理」，写拒绝。
- **卸载行为变化（主版本）**：「卸载」默认移除运行部署、撤销授权并**保留可恢复数据**；需要彻底清理
  时管理员另选「删除数据」。旧式目录完整归档，托管数据按应用归属保存和恢复。**依赖旧卸载行为做清理
  的管理脚本需要更新**。
- **同 ID 新来源重新批准**：同 ID 的新来源（插件应用）必须重新批准；数据恢复须明确选择原部署。
- **已知迁移缺口（不删，详见 acceptance.md）**：`POKE_REPLIES` / `ADMIN_RESPONSE_RULES` 等 `List[str]`
  内容键因注册表暂无 `list_str` 类型，迁移时按 60 字符截断规则会被跳过（`keep_unknown`，原文件保留）；
  schema 增列 `list_str` 后补绑。
- **凭据库非加密**：桌面环境优先系统钥匙串（`keyring`）；`FileVaultBackend` 是 0600 JSON 文件，信任
  模型与 `.env` 等价（文件权限保护），**非加密**——平台限制（stdlib 无 AES、不允许新增依赖）。

## 7. 附录：.env_example 评估（只报告，不改文件）

提案 §5 指出 `.env_example` 有 **271 个不同的未注释赋值键**，要求 3.0 收敛写入来源、新安装只需
`FLOWERIE_DATA_DIR` 等引导项。评估结论如下（**本评估不改动 `.env_example`**）：

| 分类 | 键数 | 占比 | 升级后是否还需要写在 .env |
| --- | --- | --- | --- |
| 已进配置库（`BUILTIN_KEYS` 全局键） | 229 | 84.5% | **不需要**——迁移后由配置库（WebUI / `config_store.db`）统一管理 |
| 启动环境管理（`env_managed`） | 4 | 1.5% | 需要（`WS_HOST` / `WS_PORT` / `LOG_LEVEL` / `LOG_FORMAT`；新安装另有 `FLOWERIE_DATA_DIR`，见注） |
| 账号类（`BOT_QQ`） | 1 | 0.4% | 不需要——迁移产生默认 QQ 账号记录；新增账号走 WebUI「添加账号」 |
| 连接类（`QQ_PROTOCOL` / `CLIENT_PROFILE` / `NAPCAT_*` / `MILKY_*` / `WS_TOKEN` / `HTTP_API_BASE` / `SEND_VIA_WS`） | 12 | 4.4% | 不需要——归连接记录与 `connection_params` |
| 部署引导：路径与存储类（18 键） | 18 | 6.6% | **保留**（`SETTINGS_DB_PATH`、`DATABASE_URL`、`MEMORY_PATH`、`AUDIT_LOG_PATH`、`CONTEXT_BACKUP_PATH`、`PLUGIN_DIR`、`STICKER_DIR`、`STICKER_DB_PATH`、`DIGEST_DB_PATH`、`DIGEST_EXPORT_DIR`、`PROFILE_DB_PATH`、`ARCHIVE_BASE_DIR`、`QZONE_IMAGE_DIR`、`QZONE_IMAGE_INDEX_PATH`、`QZONE_HISTORY_PATH`、`MEME_KNOWLEDGE_DB_PATH`、`GROUP_STYLE_RULES_PATH`、`GROUP_NICKNAMES_PATH`） |
| 部署引导：列表内容类（6 键） | 6 | 2.2% | 暂保留（`POKE_REPLIES`、`ADMIN_RESPONSE_RULES`、`SEARCH_BLOCKED_DOMAINS`、`SEARCH_SEARXNG_INSTANCES`、`IMAGE_ALLOWED_HOSTS`、`MCP_ALLOWED_HOSTS`——配置库暂无 `list_str` 类型，属已知缺口） |
| 账号级显示名（1 键） | 1 | 0.4% | 暂保留（`BOT_NICKNAME`） |

> 注：`FLOWERIE_DATA_DIR` 本身不在 `.env_example` 的 271 键中（3.0 新增的引导键）；新安装设置它即可
> 用默认配置库启动，其余运行参数全部取内置默认值（见 [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md)）。

**核心结论**：271 键中约 **90%（229 全局 + 13 账号/连接）迁移后不再需要手工写 `.env`**；真正必须留在
启动环境的是 5 个 `env_managed` 引导键 + 约 25 个部署路径/内容键。`.env_example` 的收敛改写属于
3.0 收尾阶段的独立工作项（配合 `list_str` 类型落地），本次发布**仅登记评估结论，不改文件**。
