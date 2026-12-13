# 记忆版本化续接记录

[CODE] 笔记以 attribute/status 与 created_at 保存版本。同属性新值令旧 current 过期，历史查询保留原写入时间；LLM 上下文只读 current。完全相同文本才跳过，不再使用相似度或去标点判等。无法可靠提取共同属性的自由文本分别保留，不把错别字或近似文字强行归并为一个属性。

[CODE] SQLite / PostgreSQL 的笔记列与 KV 历史迁移来自交接包。画像按 section 保存历史。机器人自身人格不改。

## 可选笔记清理

实现：`src/services/memory_cleanup.py`；生产 `main.py` 注入 ConfigStore 动态读取函数，后续保存的全局 memory.cleanup_* 值无需重启。

默认 enabled=False；旧 TTL 参数仅保留签名兼容，不会自动删除。启用时要求 `0 < keep < max_notes`。只清调用中的单个 `(user_id, group_id)`，先清最早 expired，必要时才清最早 current。

选择任务书允许的写入时惰性触发：写入成功后，按 UTC 判断每日、每月 1 日、每年 1 月 1 日在 HH:MM 之后是否达到条数阈值。无写入不主动唤醒，错过周期日不补跑。运维可调用 manager.cleanup(uid, gid, now) 显式执行同一判断。

周期标记存在同作用域 KV 的保留键 `__flowerie_cleanup_slot__`，随数据库重启保留，不注入 LLM 上下文。续接第 02 批将资格检查、删除与周期标记改为同一数据库事务，SQLite 双连接并发及故障回滚已回归；PostgreSQL 使用单连接事务与表锁，尚未实机验证。

## Blossom 核查

[CODE] `blossom_memory.py` 的 cosine_similarity 用于召回排序，不是写入高相似删减，因此不改检索阈值。但 `_prune` 仍会按其独立 max_entries / ttl_days 清理语义记忆，此策略尚未统一到本轮笔记开关。必须作为剩余项登记，不能宣称“所有记忆永久保留”已经验收。

## 验证入口

`tests/test_memory_versioning_cleanup.py` 使用真实 SQLite 验证版本历史、上下文、相同值跳过、日/月/年边界、默认禁清理、expired 优先、用户/群隔离、重启周期标记及元数据不进入上下文。其他结果以本轮测试日志为准。
