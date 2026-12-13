# L1 i18n 基础设施交付 — Flowerie v3.1.0（计划书 §5.4 卡 L1）

- 基线 HEAD：`bc6d3358e22457411828485bebb5477348d6071f`（L0 提交）
- 核对时间：2026-12-06 01:20（Asia/Shanghai）
- 轮次性质：**只增不改**。未动 `src/plugins/runtime.py`、`.github/workflows/*`、
  `requirements*.txt`、panel.css/模板、`main.py`；未推远端、未建 Issue。
- 证据等级：[CODE] = 本轮真实代码/实跑输出；[DOC] = 计划书/L0 声明；
  [INFERENCE] = 推断；[UNKNOWN] = 未验证。

## 1. 交付物

新包 `src/services/i18n/`（7 模块，全部 ≤700 行；ruff E/F/W/I/B 零告警 +
`ruff format --check` 通过）：

| 模块 | 行数 | 职责 |
|---|---|---|
| `catalog.py` | 277 | 最小 PO 解析器（msgid/msgid_plural/msgstr[N]/续行/转义/`#.` 注释/重复键/空译文/命名参数提取）+ `CatalogStore`（缓存键 = 语言×资源版本×命名空间，mtime+size 校验自动重载，RLock 线程安全） |
| `negotiate.py` | 254 | Accept-Language q 值解析（排除项 `q=0`、畸形条目丢弃、同 q 稳定排序）、标签规范化（连字符/大小写/编码后缀）、可配变体映射（en-GB→en-US、zh-Hant-HK→zh-TW、zh-Hans→zh-CN）+ 主语言兜底、手动优先、系统语言回退（LC_ALL/LC_MESSAGES/LANG）、最终 zh-CN。**纯函数，不设进程语言** |
| `plural.py` | 146 | 20 语言 CLDR 复数规则表（nplurals + n→下标纯函数），`plural_index/plural_category/nplurals` |
| `format.py` | 487 | 20 语言 CLDR 衍生表（月名/星期/日期顺序 YMD|DMY|MDY/12-24 时制/AM-PM/小数点/分组符/分组大小）+ `format_date/format_time/format_datetime/format_number/resolve_timezone`；`zoneinfo` 处理 IANA，无效时区→部署回退→UTC；naive 视为 UTC。**语言标签不推导时区** |
| `context.py` | 318 | 请求级只读 `I18nContext`（locale+timezone+translator+escape），contextvars 绑定（`bind_context`/`current`/模块级 `tr`/`tr_n`），`Translator` 缺译回退链 + `MissingKeyRegistry`（线程安全） |
| `check.py` | 105 | `check_resources()` 构建检查：missing-default / missing-key / empty-msgstr / duplicate-key + `summarize()` |
| `__init__.py` | 75 | 公开 API 单点导出 |

资源（ PO 纯文本，无 msgfmt 编译，加载时解析）：
- `locales/common/`：21 键通用词（L0 §18.4 common.* 建议来源）。zh-CN/en-US/ja-JP/zh-TW 为**真实译文**（P0）；
  其余 16 语言（P1-P3）为**占位文件**（同键、空译文）——`check_resources()` 恒报 336 条
  empty-msgstr，翻译交付是 L5 的卡，占位不得冒充已交付。
- `locales/ui/`：P0 四语言各 3 键（`ui.appearance.language.label|apply|applied`），证明多命名空间链路。

## 2. 接口签名（L2/L3 唯一文案入口）

```python
ctx = build_context(*, locale="zh-CN", timezone="Asia/Shanghai", store=None,
                    registry=None, escape="text"|"html", default_locale="zh-CN")
with bind_context(ctx):
    ctx.tr("common.save")
    ctx.tr("ui.appearance.language.applied", locale="en-US")
    ctx.tr_n("common.{n} item", 5)
    # 模块级（要求当前请求已绑定上下文，否则 LookupError——刻意不回退全局语言）
    tr("common.save"); tr_n("common.{n} item", 2)
ctx.format_datetime(dt); ctx.format_number(1234.5)

# 协商
negotiate(header, *, preferred=None, system_lang=None, supported=SUPPORTED_LOCALES,
          variant_map=DEFAULT_VARIANT_MAP) -> str
normalize_tag("zh_CN.UTF-8") -> "zh-CN"

# 构建检查（L6 CI 门禁入口）
check_resources(base_dir=None, *, languages=None, default_locale="zh-CN",
                namespaces=None) -> list[CheckError]
```

硬约束落实：**无任何进程级当前语言状态**——`current()` 未绑定时返回 None，
模块级 `tr()` 抛 LookupError；并发测试钉住这条（见下）。

## 3. CLDR 衍生表覆盖口径 [CODE + INFERENCE]

- **月名/星期名**：CLDR `months/days` 完整名。日期渲染语境取 format 形态：
  俄/乌/波取属格（`8 марта 2026`），其余取通格 [CLDR 衍生]。
- **日期顺序**：CLDR dateFormats 归纳（zh/ja/ko=YMV；en-US=MDY；其余 DMY）
  [CLDR 衍生]；分隔符与年/日后缀（`年`/`日`/`월`/`일`）为模式等价手写 [近似]。
- **时制**：en-US/th-TH/ar 取 12 时制 + CLDR AM/PM 标记，其余 24 [CLDR 衍生]。
- **数字**：小数点/分组符/分组大小取 CLDR decimalFormats；hi-IN 为印度 3-2 分组
  [CLDR 衍生]；ru/fr/pl/uk 分组符为 NBSP（U+00A0）[CLDR 衍生]；
  **ar 保留 ASCII 数字与西洋标点**（未做 Arabic-Indic 数字转换）[近似]；
  **负号一律 ASCII `-`**（CLDR 部分语言用 U+2212）[近似]。
- **复数**：ru/uk/pl/ar 等 CLDR cardinal 规则手写 [CLDR 衍生]；
  pt-BR/fr-FR/hi-IN 的 one 含 0（现行 CLDR）[CLDR 衍生]；
  tr-TR 取 CLDR（one: n%10==1 且 n%100!=11；旧 gettext 记 nplurals=1）[近似]。

## 4. 测试命令与真实输出 [CODE]

串行（Termux 内存 <3GB，按长期记忆约束未开 -n），Python 3.14.10：

```
python -m pytest tests/test_i18n_core.py tests/test_i18n_format.py -q
→ 116 passed in 2.57s
```

覆盖（对照 §5.4 要求）：简繁体命中；q 值排序/同 q 稳定/q=0 排除/畸形丢弃；
变体映射（en-GB/zh-Hant-HK/zh-Hans）；未知标签→系统语言→zh-CN（环境变量隔离）；
缺键回退 zh-CN + 记录 + 返回值不含内部键 + 不抛；空译文回退与记录；no-plural 降级；
模板畸形不抛；参数 HTML 转义；**并发**（4 线程×50 轮 + asyncio.gather 任务级隔离，
跑完 `current() is None`，未绑定线程看到 None）；缓存隔离（语言/命名空间/版本/mtime 重载）；
复数（ru 1/2/5/11/21/102 + en/zh + ar 6 形 + pl/uk）；DST（America/New_York
2026-03-08 切换：同一 UTC 时刻 7:00 AM vs 8:00 AM）；跨日（Shanghai）；负数；
分组（en/de/hi/NBSP）；无效时区回退链；构建检查四码 + 宿主资源快照。

基线回归（同 L0 §21 命令）[CODE]：

```
python -m pytest tests/test_webui_assets.py tests/test_webui_blossom.py \
  tests/test_webui_platform.py tests/test_platform_nav.py -q
→ 120 passed, 115 warnings in 16.08s   # 与 L0 基线一致，无回归
python -m pytest tests/test_architecture_gates.py -q
→ 6 passed in 3.65s
```

门禁 [CODE]：

```
ruff check src/services/i18n/ tests/test_i18n_*.py        → All checks passed!
ruff format --check src/services/i18n/ tests/test_i18n_*.py → 9 files already formatted
```

## 5. 资源门禁现状（给 L6 的输入）[CODE]

`check_resources()` 全量扫描结果：`336 error(s): empty-msgstr=336`
（16 个 P1-P3 语言 × 21 键空译文）。P0 四语言零错误。
L6 门禁建议按错误码分层：`missing-default/missing-key/duplicate-key` 零容忍；
`empty-msgstr` 随 L5 交付递减（或按 `languages=` 参数对 P0 先行卡口）。

## 6. 未验证项 [UNKNOWN]

1. 未在真实浏览器验收（L0 §19 同一未知项；本轮渲染产物是 Python 函数返回值，
   未接 WebUI，无 HTML 可看）。
2. PO 解析器未对 GNU gettext 官方工具链做兼容性交叉验证（无 msgfmt 二进制）；
   实现覆盖本项目所需子集（头/复数/续行/转义/注释），CJK 与 NBSP 实测可用。
3. `main.py` 未接线装配（卡片允许）；L2 的最小下一步里给出。
4. hi-IN/ar/Th 等非 P0 语言的日期模式为 CLDR 衍生归纳，未由母语者校对。

## 7. L2 的最小下一步

1. 在 WebUI 请求入口（`src/services/web_ui.py` 的请求处理处或两个壳的渲染汇聚点
   `pages.render_panel_page` / `platform_pages.render_platform_page`）从
   `Accept-Language` 头 + 用户手动选择（外观设置的语言下拉，键已备好
   `ui.appearance.*`）调用 `negotiate()` → `build_context(timezone=部署时区)` →
   `bind_context(ctx)`，请求结束自动还原（contextvars）。
2. 壳层模板的 `lang="zh-CN"` 属性改由 `ctx.locale` 注入（L0 §1.1 机器标识，
   值由 locale 决定）。
3. 之后 L3 按 L0 §18.2 注入点分 wave 把字面量改为 `ctx.tr(...)`——
   `._WIZARD_IMPL_PLACEHOLDER` 类常量保持普通字符串常量形态（L0 §4.4 警告）。
