# 任务书：记忆系统版本化改造（维护者直接下达的产品需求）

> 本任务**不属于** v3.1.0 计划书原文，是维护者在计划执行期间追加的产品逻辑变更。
> 优先级高于计划书里的四业务卡（它是既有记忆功能的缺陷修复 + 增强）。

---

## 一、需求原文（维护者原话，按时间顺序）

### 第 1 条：移除相似度删减，改为版本化

> 目前，QQ 端保存用户记忆时，当检测到高相似度记忆会根据 90% 相似度从而自动删减记忆。
> 我需要移除这个逻辑，改为：为每条记忆打上时间戳，再标一个统一属性，不同版本的关系是：
> LLM 检索时取最新的作为当前事实，但历史版本可追溯（用写入时间），并且在写入时做冲突检测 ——
> 同属性遇到新值，把旧的标为过期。

### 第 2 条：人格画像等记忆设定同口径

> 另外我记得我还有用户人格画像等记忆设定，也按照这个逻辑。
> 查找所有关于记忆的部分，都改成这个逻辑。

### 第 3 条：保留策略 —— 从「永久」到「可配置清理」

> 我需要永久不清除记忆，因为我保存的记忆通常是按年为单位计算的。
>
> （随后修正）那就设个开关决定是否清理记忆，同时将清理条数与固定清理时间变为变量，
> 可以在 WebUI 配置。
>
> （再补充）清理时间可以按日、月、年为单位。

### 最终口径（以此为准）

- **默认永久保留**（开关默认关）；**可配置**清理：开关 + 触发条数 + 保留条数 + 周期（日/月/年）+ 执行时刻，全部可在 WebUI 配置
- 记忆版本化本身**永不自动删除**：写入只追加，旧版本标 `expired`，历史永久可追溯
- 只有**显式开启清理**、且达到条数上限时，才按配置周期清理（优先清 expired，current 最后才动）

---

## 二、改造范围（所有记忆相关系统）

| 系统 | 文件 | 处理 |
| --- | --- | --- |
| 笔记记忆 | `src/services/memory_manager.py`、`src/repositories/{base,sqlite_repository,postgres_memory_repository}.py` | **版本化改造**（核心） |
| 用户人格画像 | `src/services/profile_manager.py`（`ProfileStore` / `merge_sections` / `_drop_contradicted`） | **版本化改造**（section 级） |
| 通用键值记忆 | `memory_kv` 表 | 加 `written_at` + `memory_kv_history` 历史表，旧值入历史 |
| LLM 提示词 | `src/services/prompt_builder.py` 记忆指令第 6 条 | 改写为新口径（信息变更照常记录，系统自动过期旧值） |
| 记忆钩子/解析 | `src/core/memory_hook.py`、`src/core/memory_parser.py` | 接口不变（`append_memory_text` 签名保持） |
| 配置键 | `src/config_store/schema.py` | 新增 5 个 `memory.cleanup_*` 键 |
| 花语记忆（语义向量） | `src/services/blossom_memory.py` | **先核查**是否也有"高相似度删减"；若只是检索召回阈值则不动，并在交付里写明结论 |
| 机器人人格 | `src/services/persona_manager.py` | **不动**（那是机器人自己的人设，不是用户记忆） |

---

## 三、目标数据模型

```
attribute  = 统一属性键
   · 笔记记忆：_preference_subject() 提取的主语（如「口味偏好」）；提取不出 → None（自由记忆不参与版本链）
   · 人格画像：section key（如「性格」「兴趣」）
   · 通用 kv  ：key 本身

status     = current（当前事实） | expired（被新值顶替的历史版本）

版本链     = 同 (user_id, group_id, attribute) 的多条记录，按 created_at（写入时间）排序
```

**冲突检测（写入时）**：
- 同属性 + **不同值** → 旧 `current` 标 `expired`，新记录作为 `current` 写入（**不删除任何数据**）
- 同属性 + **完全相同值** → 跳过（唯一保留的跳过，避免无意义版本膨胀）
- **移除**：`SequenceMatcher ≥ 0.85`、字符包含率 ≥ 0.8、子串包含这套相似度拦截；以及 `_is_contradiction` 的"删除旧记忆"（改为标记过期）

**LLM 检索**：`get_memory_context` / `build_profile_block` 只取 `current`；历史经 `list_attribute_history(user_id, group_id, attribute)` 追溯。

---

## 四、配置键（已登记进 `src/config_store/schema.py`，可在 WebUI 配置）

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `memory.cleanup_enabled` | bool | `False` | 清理开关（默认关 = 永久保留） |
| `memory.cleanup_max_notes` | int | `50` | 触发清理的条数上限（单用户单群，含历史版本） |
| `memory.cleanup_keep` | int | `25` | 清理后保留条数（优先保留 current） |
| `memory.cleanup_period` | enum | `monthly` | `daily` / `monthly` / `yearly`（按日 / 每月 1 日 / 每年 1 月 1 日） |
| `memory.cleanup_time` | str | `"03:00"` | 执行时刻 HH:MM（已配 ReDoS 安全正则校验） |

---

## 五、当前进度（截至交接）

### ✅ 已在工作树改好（**未提交**）

- `src/repositories/base.py`：`MemoryNote` 加 `attribute`/`status`；协议加 `list_current_notes`/`expire_note`/`list_attribute_history`
- `src/repositories/sqlite_repository.py`：memory 表幂等加列（`ALTER TABLE ... ADD COLUMN` 捕获 duplicate column）+ `idx_memory_attr`；memory_kv 加 `written_at` + `memory_kv_history` 表
- `src/repositories/postgres_memory_repository.py`：功能对等
- `src/services/memory_manager.py`：`append_memory_text` 重写为版本链写入；相似度去重与矛盾删除**已删**；`get_memory_context` 只取 current
- `src/services/profile_manager.py`：画像是 section 级版本化
- `src/services/prompt_builder.py`：LLM 记忆指令第 6 条已改
- `src/config_store/schema.py`：5 个清理配置键已登记（lead 补）

### ❌ 还差（接手请从这里开始）

1. **旧测试未改**：`tests/test_memory_manager.py` 有 4 个用例仍断言旧语义（"高相似度被跳过、只留 1 条"），现在实际留 2 条（1 current + 1 expired）→ 按新语义重写
2. **清理逻辑未实现**：配置键已登记，但 `MemoryManager` 还没有按开关/上限/周期执行清理的代码
   - 要求：开关关 → 不清理；开 → 达到 `max_notes` 后，按 `period` + `time` 到点执行（daily 每天、monthly 每月 1 日、yearly 每年 1 月 1 日的 HH:MM）
   - 执行方式：优先接既有调度 loop（`MessageRouter.start` 的 task_manager）；接线成本高则用"写入时惰性触发 + 防抖"，**在交接里写清选了哪种、为什么**
   - 清理纪律：**优先删 expired，current 最后才动**；只在单 `(user_id, group_id)` 维度，绝不跨用户
3. **`main.py` 未接线**：`MemoryManager(...)` 构造处（`main.py:209`）需读上述配置并传入
4. **设计文档**：本任务书即需求侧；仍需一份 `docs/3.1/memory-versioning.md` 记录实现口径（表结构变更、兼容迁移、blossom 核查结论）
5. **BlossomMemory 核查**：确认它没有"高相似度删减"行为；若有则同口径改造

---

## 六、必须证明（测试要求）

1. **版本链**：同属性写 3 个不同值 → 3 条记录，2 条 expired、1 条 current；context 只含最新；history 按时间倒序 3 条
2. **高相似不再拦截**：`喜欢打三角州 已退游` → `喜欢打三角洲 已退游 好家伙…`（旧逻辑会跳过）现在应为**两个版本**，旧 expired
3. **完全相同仍跳过**：同文本写两次 → 只 1 条
4. **属性隔离**：改「口味偏好」不影响「怕黑」等其他属性
5. **账号/群隔离**：同 `external_id` 在两个 `(user_id, group_id)` 下互不可见
6. **旧库兼容**：3.1 之前创建的 memory 表（无 attribute/status 列）升级后数据全在，status 默认 current
7. **画像版本化**：同 section 新值 → 旧 section 标过期，`build_profile_block` 只输出 current
8. **清理逻辑**：开关关 → 无论多少条都不删；开 + 超上限 → 按 keep 保留、expired 优先清理；周期到点判定（daily/monthly/yearly 各一例，含跨月跨年边界）；**只清本用户本群**
9. **永久保留默认**：默认配置下（`cleanup_enabled=False`）任何写入/读取路径都不产生删除

---

## 七、纪律

- 不 FAKE PASS；证据等级 `[CODE]/[DOC]/[FIXTURE]/[INFERENCE]/[UNKNOWN]`
- 不推送远端、不建 Issue
- `src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*` 禁改
- 新增/修改的正则必须过 `tests/test_code_scanning_redos.py`（量词摊平）
- 现有安全闸门（`validate_memory_content`、user_id 寻址边界）**保留不动**
- 现有测试 `test_memory_gate.py`、`test_memory_parser.py`、`test_prompt_injection_memory.py` 不能退化
