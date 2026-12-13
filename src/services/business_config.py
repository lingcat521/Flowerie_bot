"""B4 账号配置（后端半边）：业务键登记 + 账号级生效值 + 收件保留期清理。

契约源：docs/3.1 计划书 §二.6 + §三 B4（本轮只做后端半边；设置页 UI 半边待 L2
释放 WEBui 文件后另开卡，取数走本模块的 ``effective`` / ``effective_report``）。

**键登记（两条路径，均为正式登记）**：

- 全局类业务键（``business.enabled`` / ``business.inbox_retention_days`` /
  ``business.auto_reply_policy``）登记在 ``schema.BUILTIN_KEYS``，随 ``ConfigStore``
  构造自动落 ``config_keys`` 表；键名**沿用 B2 实际读取的小写点分名**
  （``src/runtime/business_event_ingress.py:BUSINESS_TOGGLE_KEY``），此处是给 B2
  用的键补正式登记。
- 账号级非继承键（``business.auto_reply_sessions`` / ``business.x_poll_enabled``）
  照 ``x_binding.py:87-99`` 的 ``register_keys`` 运行时登记模式
  （``_key`` 工厂强制 global，不能用它）——账号级、``inheritable=False``，
  由组合根启动时调 :func:`register_business_keys`（幂等）。

**「一次只允许一条自动回复路径」**：``business.auto_reply_policy`` 是唯一开关——
``off`` / ``allowed_only`` / ``all`` 三选一，允许清单（``business.auto_reply_sessions``）
只在 ``allowed_only`` 下生效；不存在第二条并行开关，也不要求管理员手改环境变量
（全部走配置库登记键）。

**默认值安全（关闭优先）**：``business.enabled`` 默认 False、``auto_reply_policy``
默认 ``off``——未显式开启前事件一律走原路由（与 B2「未写入视为关闭」一致）。

**保留期清理（账号隔离）**：:func:`prune_inbox` 只删**该账号**的过期数据——
``BusinessRepository.delete_sessions_before`` / ``delete_messages_before`` /
``delete_messages_without_session`` 的 DELETE 语句全部带 ``account_id`` WHERE 条件，
清理 A 账号时 B 账号一行都不动（测试覆盖）。``retention_days=0`` 为永久保留，
直接返回未清理。

来源口径（``resolution.resolve`` / ``effective_report``）：``builtin``（内置默认）→
``global`` → ``platform:<id>``（提供 platform_id 时）→ ``account:<account_id>``；
``effective_report`` 的 ``levels`` 里被更具体作用域覆盖的已设值为 ``pending``。
revision 冲突（``ConfigConflictError``）由本层**透传**给调用方（UI 半边映射 409）。

证据等级：[CODE] 本模块实现 + tests/test_business_config.py 覆盖；未接线组合根
（main.py 属后续 wave），未做真机联调。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.config_store.resolution import effective_report, resolve
from src.config_store.schema import SCOPE_ACCOUNT, ConfigKey
from src.config_store.store import ConfigConflictError, ConfigStore
from src.repositories.business_repository import BusinessRepository

__all__ = [
    "ConfigConflictError",
    "BUSINESS_ENABLED_KEY",
    "INBOX_RETENTION_DAYS_KEY",
    "AUTO_REPLY_POLICY_KEY",
    "AUTO_REPLY_SESSIONS_KEY",
    "X_POLL_ENABLED_KEY",
    "AUTO_REPLY_POLICY_OFF",
    "AUTO_REPLY_POLICY_ALLOWED_ONLY",
    "AUTO_REPLY_POLICY_ALL",
    "AUTO_REPLY_POLICIES",
    "ACCOUNT_BUSINESS_KEYS",
    "PruneResult",
    "register_business_keys",
    "effective",
    "effective_report_for_account",
    "set_account",
    "delete_account",
    "business_enabled",
    "inbox_retention_days",
    "auto_reply_policy",
    "auto_reply_sessions",
    "set_auto_reply_sessions",
    "auto_reply_targets",
    "x_poll_enabled",
    "config_business_toggle",
    "prune_inbox",
]

# ---------- 键名（与 schema.BUILTIN_KEYS / 运行时登记保持单一出处）----------

#: 业务总开关（B2 BUSINESS_TOGGLE_KEY 同名；global 登记可按 account 覆盖）。
BUSINESS_ENABLED_KEY = "business.enabled"
#: 收件保留期天数（0=永久；可继承覆盖）。
INBOX_RETENTION_DAYS_KEY = "business.inbox_retention_days"
#: 自动答复范围枚举（唯一开关，见模块 docstring 的「一次只允许一条自动回复路径」）。
AUTO_REPLY_POLICY_KEY = "business.auto_reply_policy"
#: 自动答复允许会话清单（account 作用域、不继承；allowed_only 下生效）。
AUTO_REPLY_SESSIONS_KEY = "business.auto_reply_sessions"
#: 账号 X 提及轮询开关（account 作用域、不继承：轮询归属账号）。
X_POLL_ENABLED_KEY = "business.x_poll_enabled"

AUTO_REPLY_POLICY_OFF = "off"
AUTO_REPLY_POLICY_ALLOWED_ONLY = "allowed_only"
AUTO_REPLY_POLICY_ALL = "all"
AUTO_REPLY_POLICIES = (AUTO_REPLY_POLICY_OFF, AUTO_REPLY_POLICY_ALLOWED_ONLY, AUTO_REPLY_POLICY_ALL)

#: 账号级非继承键（运行时登记，幂等；``_key`` 工厂强制 global 故不能用）。
ACCOUNT_BUSINESS_KEYS: tuple[ConfigKey, ...] = (
    ConfigKey(
        key=AUTO_REPLY_SESSIONS_KEY,
        scope_kind=SCOPE_ACCOUNT,
        value_type="json",
        default_value=[],
        inheritable=False,
        description="自动答复允许会话键集合（auto_reply_policy=allowed_only 时生效；"
        "JSON 数组，元素为 SessionKey.composite()；不参与继承）",
    ),
    ConfigKey(
        key=X_POLL_ENABLED_KEY,
        scope_kind=SCOPE_ACCOUNT,
        value_type="bool",
        default_value=False,
        inheritable=False,
        description="该账号 X 提及轮询开关（不继承：轮询任务按账号归属，未写入视为关）",
    ),
)


def register_business_keys(store: ConfigStore) -> int:
    """登记账号级业务键（幂等）：已登记的键更新元数据，**不触碰已写入取值**。

    组合根启动时调用一次；本模块各写接口也会先调它（UPSERT 语义，重复调用无副作用）。
    """
    return store.register_keys(ACCOUNT_BUSINESS_KEYS)


def _ensure_registered(store: ConfigStore) -> None:
    """服务入口幂等登记一次，避免「忘记在组合根调 register_business_keys」就用不了。"""
    register_business_keys(store)


# ---------- 生效值取数（UI 半边的唯一取数口）----------


def effective(store: ConfigStore, account_id: str, key: str, platform_id: Optional[str] = None) -> tuple[Any, str]:
    """取某账号下某键的**生效值 + 来源**（复用 ``resolution.resolve`` 口径）。

    :return: ``(value, source)``，source ∈ ``"builtin"`` / ``"global"`` /
        ``"platform:<id>"`` / ``"account:<account_id>"``（与 ``resolve`` 的
        ``scope_label`` 一致；``effective_report`` 另提供 pending 级覆盖信息）。
    :raises KeyError: 键未登记。
    """
    _ensure_registered(store)
    return resolve(store, SCOPE_ACCOUNT, account_id, key, platform_id=platform_id)


def effective_report_for_account(
    store: ConfigStore, account_id: str, key: str, platform_id: Optional[str] = None
) -> dict:
    """账号级 ``effective_report``（UI 半边展示「生效值 / 来源 / 被覆盖级」）。

    返回结构见 ``resolution.effective_report``：
    ``{"key", "value_type", "inheritable", "effective_value", "effective_scope",
       "default_value", "pending_changes", "levels": [...]}``。
    """
    _ensure_registered(store)
    return effective_report(store, SCOPE_ACCOUNT, account_id, key, platform_id=platform_id)


# ---------- 账号级写接口 ----------


def set_account(
    store: ConfigStore,
    account_id: str,
    key: str,
    value: Any,
    *,
    actor: str = "webui",
    expect_revision: Optional[int] = None,
) -> int:
    """在账号作用域写入覆盖值（normalize/validate 非法值抛 ValueError，旧值保留）。

    :param expect_revision: 乐观锁；与当前 revision 不符抛
        :class:`ConfigConflictError`（UI 半边映射 HTTP 409，本层只透传不吞错）。
    :return: 写入后的 revision。
    :raises KeyError: 键未登记（业务键请用本模块的键名常量）。
    """
    _ensure_registered(store)
    return store.set(SCOPE_ACCOUNT, account_id, key, value, expect_revision=expect_revision, actor=actor)


def delete_account(
    store: ConfigStore, account_id: str, key: str, *, actor: str = "webui", expect_revision: Optional[int] = None
) -> bool:
    """删除账号作用域覆盖值，**恢复继承**（回落 platform/global/builtin）。

    :return: True 表示原有过账值被删除；False 表示该账号原本就未写（无变化）。
    """
    _ensure_registered(store)
    return store.delete(SCOPE_ACCOUNT, account_id, key, expect_revision=expect_revision, actor=actor)


# ---------- 类型化取值（组合根 / UI 取数共用）----------


def business_enabled(store: ConfigStore, account_id: str, platform_id: Optional[str] = None) -> bool:
    """业务总开关的生效值（默认安全：未显式开启为 False）。"""
    value, _source = effective(store, account_id, BUSINESS_ENABLED_KEY, platform_id=platform_id)
    return bool(value)


def inbox_retention_days(store: ConfigStore, account_id: str, platform_id: Optional[str] = None) -> int:
    """收件保留期天数（生效值；0=永久）。"""
    value, _source = effective(store, account_id, INBOX_RETENTION_DAYS_KEY, platform_id=platform_id)
    return int(value)


def auto_reply_policy(store: ConfigStore, account_id: str, platform_id: Optional[str] = None) -> str:
    """自动答复范围政策（生效值；off/allowed_only/all）。"""
    value, _source = effective(store, account_id, AUTO_REPLY_POLICY_KEY, platform_id=platform_id)
    return str(value)


def auto_reply_sessions(store: ConfigStore, account_id: str) -> list[str]:
    """自动答复允许会话清单（account 作用域、不继承；未写为空）。

    元素为 ``SessionKey.composite()``；自动去重并保持稳定顺序。
    """
    _ensure_registered(store)
    value, _source = effective(store, account_id, AUTO_REPLY_SESSIONS_KEY)
    if not isinstance(value, list):
        return []
    seen: dict[str, None] = {}
    for item in value:
        text = str(item)
        if text:
            seen.setdefault(text, None)
    return list(seen)


def set_auto_reply_sessions(store: ConfigStore, account_id: str, sessions: list[str], *, actor: str = "webui") -> int:
    """写入自动答复允许会话清单（JSON 数组；空清单 + allowed_only = 实质不自动答复）。"""
    unique: list[str] = []
    seen: set[str] = set()
    for item in sessions:
        text = str(item)
        if text and text not in seen:
            seen.add(text)
            unique.append(text)
    return set_account(store, account_id, AUTO_REPLY_SESSIONS_KEY, unique, actor=actor)


def auto_reply_targets(store: ConfigStore, account_id: str, platform_id: Optional[str] = None) -> Optional[list[str]]:
    """唯一的自动回复路径裁决：按生效政策返回允许自动答复的会话清单。

    - ``off`` → ``[]``：不自动答复（任何会话都不走自动回复路径）；
    - ``allowed_only`` → 允许清单（``auto_reply_sessions``）；
    - ``all`` → ``None``：全部会话都允许（调用方据此放行，区别于空清单）。

    一次只允许一条自动回复路径：政策是唯一开关，清单只在 ``allowed_only`` 下生效。
    """
    policy = auto_reply_policy(store, account_id, platform_id=platform_id)
    if policy == AUTO_REPLY_POLICY_ALL:
        return None
    if policy == AUTO_REPLY_POLICY_ALLOWED_ONLY:
        return auto_reply_sessions(store, account_id)
    return []


def x_poll_enabled(store: ConfigStore, account_id: str) -> bool:
    """该账号 X 提及轮询开关（account 作用域、不继承；未写为 False）。"""
    value, _source = effective(store, account_id, X_POLL_ENABLED_KEY)
    return bool(value)


def config_business_toggle(store: ConfigStore) -> Callable[[str], bool]:
    """用配置库构造 B2 的 ``BusinessToggle``（组合根默认实现）。

    account 覆盖 > global > builtin（False）；读取异常按「关闭」处理
    （B2 契约：开关读取失败不漏答，降级原路由）。
    """

    def toggle(account_id: str) -> bool:
        try:
            return business_enabled(store, account_id)
        except Exception:  # noqa: BLE001 - 开关读取失败视为关闭（B2 降级契约）
            return False

    return toggle


# ---------- 收件保留期清理（账号隔离）----------

#: 一天的秒数（保留期换算用，不引入 calendar 依赖）。
_SECONDS_PER_DAY = 86400.0


@dataclass(frozen=True)
class PruneResult:
    """一次保留期清理的结果（按账号隔离，只反映被清理的那个账号）。"""

    account_id: str
    retention_days: int
    cutoff: float
    deleted_sessions: int
    deleted_messages: int
    pruned: bool

    @property
    def total_deleted(self) -> int:
        return self.deleted_sessions + self.deleted_messages


def prune_inbox(
    repo: BusinessRepository, account_id: str, retention_days: int, *, now: Optional[float] = None
) -> PruneResult:
    """按保留期清理**一个账号**的过期会话/消息。

    - ``retention_days == 0``：永久保留，直接返回未清理（``pruned=False``）；
    - ``retention_days < 0``：非法，抛 ValueError（配置库 validation min 0 的同口径）；
    - 删除顺序（单事务）：过期会话 → 该账号会话已不存在的消息（悬挂引用）→
      过期消息；三条 DELETE 全部带 ``account_id`` WHERE 条件，**绝不跨账号**。

    :param now: 清理基准时间（默认 ``time.time()``）；测试可注入确定性时钟。
    """
    days = int(retention_days)
    if days < 0:
        raise ValueError(f"保留期不能为负数: {retention_days!r}")
    base = float(now) if now is not None else time.time()
    if days == 0:
        return PruneResult(
            account_id=account_id,
            retention_days=days,
            cutoff=base,
            deleted_sessions=0,
            deleted_messages=0,
            pruned=False,
        )
    cutoff = base - days * _SECONDS_PER_DAY
    with repo.transaction() as conn:
        deleted_sessions = repo.delete_sessions_before(account_id, cutoff, conn=conn)
        deleted_messages = repo.delete_messages_without_session(account_id, conn=conn)
        deleted_messages += repo.delete_messages_before(account_id, cutoff, conn=conn)
    return PruneResult(
        account_id=account_id,
        retention_days=days,
        cutoff=cutoff,
        deleted_sessions=deleted_sessions,
        deleted_messages=deleted_messages,
        pruned=True,
    )
