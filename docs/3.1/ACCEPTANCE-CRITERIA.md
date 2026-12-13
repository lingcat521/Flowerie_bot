# 花璃 Flowerie 验收标准（v3.1.0 交接版 · 无 push 模式）

> 本版按维护者要求删去了「push 后 CI 三项全绿」这一节：接手方（GPT）**不负责推送远端**，
> 也不需要等 CI。CI 与推送由维护者本人在验收时执行。其余全部保留，作为接手方的硬门槛。

## 一、本地必须全绿（硬门槛）

> **接手方不推送远端，也不需要等 GitHub Actions。CI 的等价物 = 接手方自己在本地跑全套测试**
> （维护者原 CI 三项：CI test job / Acceptance / Build，对应下面 1–6 的本地口径）。
> 每一项都要附**真实命令与实际输出**，不许只写「已通过」。

1. `ruff check .` —— 零告警
2. `python3 -m compileall -q src/ main.py` —— 全部编译通过
3. 架构门禁 `tests/test_web_ui_persona_knowledge.py::test_core_modules_stay_slim`：
   - `src/services/web_ui.py` ≤ 460
   - `src/services/web_ui_assets.py` ≤ 120
   - `src/services/ai_client.py` ≤ 430
   - `src/services/config_service.py` ≤ 700
   - `src/core/message_router.py` ≤ 650
   - 超限即「上帝类回归」，必须拆分而不是放宽上限
4. **全量 pytest**：`python3 -m pytest -q -n 2 --ignore=tests/e2e`（Android 约 5–7 分钟；
   基线量级 3700+ collected、3700+ passed，见 `docs/3.1/HANDOFF-STATUS.md` §六实测）
5. **分组复跑**（等价原 CI 的 test job 分片）：
   - `python3 -m pytest -q tests/sdk`（五语言 SDK 契约）
   - `python3 -m pytest -q tests/webui`（若该目录不存在，用 `tests/test_webui_*.py` 系列代替并写明）
   - `python3 -m pytest -q tests/e2e`（**环境相关**：本机无浏览器二进制时如实记「未执行/待验」，
     不得跳过而不写）
6. **验收脚本**：`python3 tests/acceptance_check.py`（原 Acceptance job：起 Web UI + HTTP
   round-trip + 安全 + pytest + ruff）；若该脚本依赖推送/远端，则在本机跑其本地部分并说明。
7. 其它本地门禁：`tests/test_code_scanning_redos.py`（新增正则字面量必须先过）、
   `tests/test_architecture_gates.py`（Gate P/B）、`tests/test_protocol_coupling.py`
8. 新增功能必须有对应测试；修 bug 必须有回归用例

## 二、绝不 FAKE PASS（纪律红线）

- BLOCKED 项照实写，不结案成 CLOSED
- 不删 docs 里的缺口台账
- 不把 `[UNKNOWN]` 改成 `SUPPORTED`、不把「未验证」改成「已支持」
- 不删失败测试或 fixture
- 数字一律给可追溯出处（test / grep / CI / fixture）
- 证据等级标注：`[CODE]` / `[DOC]` / `[FIXTURE]` / `[MVP]` / `[INFERENCE]` / `[UNKNOWN]`

## 三、禁改文件（碰了就算破坏基线）

- `src/plugins/runtime.py`
- `requirements.txt` / `requirements-dev.txt`（除登记新依赖）
- `.github/workflows/*`

## 四、文档同步（发版前检查清单）

- [ ] `pyproject.toml` version
- [ ] `CHANGELOG.md` 新版本条目
- [ ] `README.md` 徽章（测试数用 `pytest --collect-only` 实测，不能估）
- [ ] `docs/README.md` 头部「对应 vX.Y.Z」
- [ ] 全部「当前版本 **vX.Y.Z**」字样（grep 一遍）
- [ ] 提交前 `git status` 全量看一眼（禁用白名单 add）

## 五、交付边界（接手方必须遵守）

- **不推送远端**（`git push` 由维护者本人执行）
- **不建 Issue / 不建 PR / 不发起任何公开发布**
- 真实账号发送、真实网关联调等外部动作，等维护者另行授权
- 提交一律留在本地仓库（工作副本 `/storage/emulated/0/Flowerie_bot`，分支 `feat/3.1.0`）

## 六、环境事实（Android/Termux）

- `/storage/emulated` 是 **noexec** 挂载：编译产物必须放 `$TMPDIR`
- 可用内存 < 3GB 时 `pytest -n 4` 会被系统 kill（用 `-n 2`）
- `tests/test_plugin_runtime.py` 的崩溃/超时用例并行时超时判定不准，需单独串行跑
- 无浏览器二进制：真实三端视觉对照只能记「视觉待验」
