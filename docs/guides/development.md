# 开发

> 当前版本 **v4.1.1**。SDK 三层架构见 [sdk.md](../reference/sdk.md)，安全边界见 [security.md](../reference/security.md)，
> 历史审计报告见 [archive/](../archive/README.md)。

> **v2.14.x 新增**：私聊（按 QQ 号完全隔离的上下文 / 记忆 / 人格 / 预算）与 Web UI 第 12 页签「私聊」；
> AI 自主工具层（QQ空间 / 群管 / 记忆 + 定时发动态，默认关）；群内管理指令 `/admin` `/mute` `/unmute`；
> 窄屏导航抽屉（纯 CSS 零 JS）。v2.10.0 为群管理控制台 + QQ空间，v2.9.x 为群友画像与每日摘要。
> 详见 [CHANGELOG](../../CHANGELOG.md)。

## 环境

```bash
pip install -r requirements.txt          # 运行依赖
pip install -r requirements-dev.txt      # pytest / pytest-asyncio / pytest-xdist / ruff
```

## 测试

```bash
pytest                                    # 全部（实机用例默认 skip）
pytest tests/test_config_service.py       # 单文件
pytest -m "not real_device"               # 排除实机用例

# 并行（pytest-xdist），已含 Rust/Java 编译缓存
#   -n 4  最快，但 test_plugin_runtime 的崩溃/超时用例
#         在并行下 CPU 争抢会让超时判定不准，需单独串行跑
#   -n 2  更稳，内存压力小（耗时与通过数因机器而异，以当次输出为准）
pytest -n 4 --ignore=tests/e2e --ignore=tests/test_plugin_runtime.py
pytest tests/test_plugin_runtime.py       # 13s，单独串行

# 内存紧张时用这条（整机被系统 kill 不是测试失败，降到 -n 2 即可）
pytest -n 2 --ignore=tests/e2e
```

**四层测试必须分清**（不要把手工测试伪装成 CI 自动测试；分层口径见 [tests/integration/README.md](../../tests/integration/README.md)）：

## 性能基准

```bash
python3 scripts/bench.py            # 微基准：单次操作多快（约 1 分钟）
python3 scripts/bench.py --quick    # 快速版
python3 scripts/bench.py --json     # JSON，便于跨机器对比

python3 scripts/bench_load.py       # 负载基准：多群+附件并发（五档约 1 分钟）
python3 scripts/bench_load.py --tier 3   # 单档

python3 scripts/bench_stress.py     # 全功能压测：9 个子系统同时跑

python3 scripts/bench_resources.py  # 资源谱系：CPU/内存/磁盘IO/fd

python3 scripts/bench_gpu.py --pid <花璃服务PID>   # 采样目标服务进程的 /proc/<pid>，检查零 GPU 调用路径（不加 --pid 只检脚本自身）
```

只测纯本地计算（不含网络与 LLM）。基线数据与树莓派可行性见
[performance.md](performance.md)。
| 层 | 位置 | 命令 | 当前状态 |
| :--- | :--- | :--- | :--- |
| unit / 静态（含架构 Gate） | `tests/test_*.py` | `pytest -q -rs --ignore=tests/sdk --ignore=tests/webui --ignore=tests/e2e` | 通过/跳过数以当次运行日志为准（本地建议 `-n 2`；CI 装全工具链，skip 更少） |
| 多语言 SDK 最小插件实测 | `tests/sdk/` | `pytest -q -s tests/sdk/` | **84**：真 build（go/rustc/javac/tsc…）→ 真加载 → ping/echo/event/call/权限/关机 + 群管/QQ空间/私聊动作 |
| Plugin WebUI（真服务器 + 真插件进程） | `tests/webui/` | `pytest -q -s tests/webui/` | **104**：HTTP / 静态 / 安全 / 隔离 / 动作 / 插件间通信 |
| 真浏览器 E2E（Playwright Chromium） | `tests/e2e/` | `pytest -q -rs -s tests/e2e/` | **23**：真 WebUI 服务器 + 真插件进程 + 真 Chromium；缺浏览器即 `BLOCKED BY ENVIRONMENT` skip（**绝不写 PASS**） |
| 实机 integration（可自动判定） | `tests/integration/` | `pytest tests/integration -q -rs` + 环境变量 | **22**，默认全 skip：需真实协议端 + 测试群 |

真浏览器 E2E 准备与分层跑法：

```bash
pip install playwright && python -m playwright install --with-deps chromium
pytest -q -rs -s tests/e2e/                            # 全部（浏览器层）
pytest -q -rs tests/e2e/test_plugin_chain_engine.py     # 只跑引擎层（真插件进程 + Core Router，任何环境可跑）
```

本机缺依赖（aiohttp / pydantic / httpx）时的跑法：

```bash
PYTHONPATH=$HOME python3 -m pytest -p stubplug tests/ -q            # 最小 stub（与 CI 同一基线）
PYTHONPATH=$HOME python3 -m pytest -p stubplug -p stubio tests/ -q  # 追加 aiohttp/websockets stub（跑更宽的导入链）
```

> **数字口径**（重要）：测试数与通过/skip 数会随新增用例和本机工具链变化，**以当次 `pytest`/CI 日志的实际汇总行为准**，本文不再手抄固定数字。
> 本机（Termux）单次跑全量在 Android 上易被 OOM kill，故按文件分批或 `-n 2`（内存 < 3GB 时 `-n 4` 会被系统 kill）；
> `tests/test_plugin_runtime.py` 的崩溃/超时用例并行下超时判定不准，需单独串行跑；
> skip 数随本机装了哪些工具链而变，**不是失败**。以 CI 日志的实际汇总行为准。
>
> 带 commit 的历史数字：**2.14.2+（57f2f03）CI 2552 / 22 skip**；**2.14.2（1a7529d）CI 2548 / 22 skip**；**2.10.0（8742871）CI 2484 / 22 skip**；**2.8.0（923a6ee）CI 2580 / 39 skip**；
> **2.3.0（2026-09-25）发布时记录 1121 个测试**；**2.3.0–2.6.0 期间长期沿用 2288**
> （见 [CHANGELOG](../../CHANGELOG.md)）——都是各时期的基线，已不是当前值。查当前数字一律看本表与本注。

## 代码检查

```bash
ruff check .        # lint（E/F/W/I/B 规则集，line-length=120）
```

## CI（三档 workflow + CodeQL 默认分析）

| workflow / job | 触发 | 内容 |
| :--- | :--- | :--- |
| `ci.yml` → **test** | push main / PR | Python **3.14**（v2.17.1 起从 3.9/3.12 收敛为单档）+ PostgreSQL 16 service + Node 20 + lua/R 工具链；`ruff check .` → `pytest -q -s tests/sdk/` → `pytest -q -s tests/webui/` → 主套件（`--ignore` 三个专项目录，带 `TEST_POSTGRES_URL`） |
| `ci.yml` → **webui-e2e** | 同上 | `continue-on-error`：装 Playwright Chromium 后跑 `pytest -q -rs -s tests/e2e/`（真浏览器证据由 CI 产出） |
| `acceptance.yml` | push main / PR | `python tests/acceptance_check.py`：起真实 Web UI + 真 HTTP + `.env` round-trip + 零 JS/安全 + pytest + ruff，逐项 `rec()`（37 项），非 0 即失败 |
| `compiler.yml` | release created | 5 个平台 × builtin/portable 打包 + Termux 源码包 → 上传 Release 资产（见 [install-release-guide.md](install-release-guide.md)） |
| CodeQL | 仓库默认分析设置（无独立 workflow 文件） | `actions` / `javascript-typescript` / `python`；告警逐条判定见 [security.md](../reference/security.md) |

**行数护栏**（`tests/test_web_ui_persona_knowledge.py`）：`web_ui.py` ≤460、`web_ui_assets.py` ≤120、
`ai_client.py` ≤430、`config_service.py` ≤700、`message_router.py` ≤650 —— 超限请继续拆分，而不是提高上限。
v2.6.0 为 Layer A/B 在护栏内落盘，抽出薄模块：`core/reply_splitter.py`（切分核心）、
`core/stream_reply.py`（流式编排）、`core/memory_hook.py`（记忆更新 hook）、`services/ai_streaming.py`
（句子缓冲 + SSE）；当前实测 `message_router.py` 649 行、`ai_client.py` 430 行，均在上限内（以 `wc -l` 为准）。

## 目录结构

```text
src/
├── core/           # 消息路由（委托 AiGateway）/组装/策略/预算/ReplyPlan/WS 服务
├── services/       # AI 客户端/记忆/文件解析/发送/表情包/MCP/配置服务/Web UI（webui_panels + webui_render）
├── plugins/        # 插件运行时：manager / runtime / runner / permissions / installer / webui_security / router
├── sdk/            # 中层 SDK（零 OneBot 命名的领域层）
├── adapters/       # 下层适配层（onebot/ + testkit/）：唯一接触协议语义的地方
├── transport/      # 反向 WS 服务器 / 正向 WS 客户端 / 动作通道
├── repositories/   # 存储层（SQLite 默认；Postgres*Repository 平行实现）
└── utils/          # 日志脱敏/trace/指标/熔断/过期容器/任务管理
plugin_sdk/         # 上层插件 SDK（随插件分发的零依赖副本）
scripts/            # gen_api_md.py（生成 docs/reference/api.md）、multi_reply_demo.py（SPLIT_REPLY_* 预演）、bench*.py（含 bench_gpu.py --pid）、check_imports.py、generate_env_example.py
tools/              # 架构图 / 全量依赖图 / 配置库键索引 / 语言包 / 面板预览 / 应用 CLI
tests/
├── test_*.py       # 主套件 + 架构 Gate（契约/能力/未知容错/多实例/资源/跨协议等价…）
├── sdk/            # 多语言最小插件实测（13 种语言真编译真运行）
├── webui/          # Plugin WebUI 专项（真服务器 + 真插件进程）
├── e2e/            # 真浏览器 E2E（Playwright Chromium）
├── integration/    # 实机 integration（需真实协议端，默认 skip）
├── plugins/        # 测试用插件夹具（doc_example / sdk_plugin / multilang…）
└── fixtures/       # 协议语料与客户端夹具（napcat / llbot / milky…）
docs/               # 文档（索引见 docs/README.md）
```

## Bot SDK 开发

- 分层方向单一：上层 `plugin_sdk/flowerie_sdk/` → 中层 `src/sdk/`（零 OneBot 命名）→ 下层 `src/adapters/onebot/`。
- 新增平台能力只改下层（dto / transformer / adapter），中上层不动；协议耦合由 Gate 测试锁基线（只许减少）。
- 测试：`tests/test_sdk_*.py`、`tests/test_adapter_contract.py`、`tests/test_architecture_gates.py`。
- 文档：[sdk.md](../reference/sdk.md) / [api.md](../reference/api.md) / [plugin-developer-guide.md](../plugins/plugin-developer-guide.md)。

## 存储后端扩展（SQLite 默认 / PostgreSQL 可选）

- 业务只依赖 Repository 接口（`src/repositories/base.py`、`blossom_memory_repository.py`）；
  新增后端 = 平行实现接口（参考 `Postgres*Repository`），用 `STORAGE_BACKEND` 切换。
- 迁移工具幂等 + 失败安全（源库不动）：
  `python -m src.services.storage_migrate --sqlite ./data/memory.db --postgres <DSN> [--blossom ./data/blossom_memory.db]`
- CI 用 PostgreSQL service（`TEST_POSTGRES_URL`）真跑 CRUD；API URL 一律过 SSRF 校验、记忆文本过
  `sanitize_untrusted_text`、metrics label 仅低基数（operation/result，禁 id 类）。
