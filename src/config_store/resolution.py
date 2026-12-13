"""配置取值的作用域解析（design.md §2）。

五级优先级（仅 inheritable=true 的键逐级回退）：

    会话覆盖 > 账号覆盖 > 软件默认 > 全局默认 > 内置默认

非继承键（inheritable=false）只在自身作用域查找，未写入时返回内置默认。
应用授权不参与继承（「按已批准范围取交集，不能靠配置继承扩大权限」）——本模块不处理授权。

conversation 作用域的 scope_id 是 SessionKey.composite()（f"{account_id}|{type}|{external_id}|{extra}"），
按账号回退时从中解析 account_id；账号到软件的回退需要 platform_id（由账号作用域运行时提供，
未提供时跳过软件级，不猜测）。
"""

from __future__ import annotations

from typing import Any

from .schema import SCOPE_ACCOUNT, SCOPE_CONVERSATION, SCOPE_GLOBAL, SCOPE_PLATFORM
from .store import ConfigStore

# 解析链（从最具体到最粗）：会话 > 账号 > 软件 > 全局
_LADDER: tuple[str, ...] = (SCOPE_CONVERSATION, SCOPE_ACCOUNT, SCOPE_PLATFORM, SCOPE_GLOBAL)

_BUILTIN = "builtin"


def scope_label(scope_kind: str, scope_id: str) -> str:
    """作用域的可读标签：global -> "global"；其余 -> "account:acc_xxx"。"""
    if scope_kind == SCOPE_GLOBAL:
        return SCOPE_GLOBAL
    return f"{scope_kind}:{scope_id}"


def _scope_chain(scope_kind: str, scope_id: str, platform_id: str | None) -> list[tuple[str, str]]:
    """构造回退链（最具体在前）。给定起点越粗，链越短。"""
    chain: list[tuple[str, str]] = []
    if scope_kind == SCOPE_CONVERSATION:
        chain.append((SCOPE_CONVERSATION, scope_id))
        account_id = scope_id.split("|", 1)[0] if scope_id else ""
        if account_id:
            chain.append((SCOPE_ACCOUNT, account_id))
        if platform_id:
            chain.append((SCOPE_PLATFORM, platform_id))
    elif scope_kind == SCOPE_ACCOUNT:
        chain.append((SCOPE_ACCOUNT, scope_id))
        if platform_id:
            chain.append((SCOPE_PLATFORM, platform_id))
    elif scope_kind == SCOPE_PLATFORM:
        chain.append((SCOPE_PLATFORM, scope_id))
    chain.append((SCOPE_GLOBAL, ""))
    return chain


def resolve(store: ConfigStore, scope_kind: str, scope_id: str, key: str,
            platform_id: str | None = None) -> tuple[Any, str]:
    """解析某个作用域下某键的生效取值，返回 (value, source_scope)。

    source_scope 为生效来源的标签：如 "conversation:acc_x|group|123|"、"account:acc_y"、
    "global" 或 "builtin"（内置默认值）。
    """
    meta = store.get_key_meta(key)
    if meta is None:
        raise KeyError(f"未知配置键: {key}")
    if not meta.inheritable:
        hit = store.get_with_revision(scope_kind, scope_id, key)
        if hit is not None:
            return hit[0], scope_label(scope_kind, scope_id)
        return meta.default_value, _BUILTIN
    for kind, sid in _scope_chain(scope_kind, scope_id, platform_id):
        hit = store.get_with_revision(kind, sid, key)
        if hit is not None:
            return hit[0], scope_label(kind, sid)
    return meta.default_value, _BUILTIN


def effective_report(store: ConfigStore, scope_kind: str, scope_id: str, key: str,
                     platform_id: str | None = None) -> dict:
    """列出该键每一级作用域的取值，供 UI 展示「当前生效值 / 待处理修改」。

    返回：
      {"key", "value_type", "inheritable", "effective_value", "effective_scope",
       "default_value", "pending_changes": int,
       "levels": [{"scope_kind", "scope_id", "label", "value", "set", "state"}]}
    state ∈ effective（生效）/ pending（已设但被更具体的作用域覆盖）/ unset（未设置）。
    """
    meta = store.get_key_meta(key)
    if meta is None:
        raise KeyError(f"未知配置键: {key}")
    if meta.inheritable:
        chain = _scope_chain(scope_kind, scope_id, platform_id)
    else:
        chain = [(scope_kind, scope_id)]
    levels: list[dict] = []
    effective_value: Any = None
    effective_scope: str | None = None
    effective_index: int | None = None
    for index, (kind, sid) in enumerate(chain):
        hit = store.get_with_revision(kind, sid, key)
        if hit is None:
            levels.append({
                "scope_kind": kind, "scope_id": sid, "label": scope_label(kind, sid),
                "value": None, "set": False, "state": "unset",
            })
            continue
        levels.append({
            "scope_kind": kind, "scope_id": sid, "label": scope_label(kind, sid),
            "value": hit[0], "set": True,
            "state": "effective" if effective_index is None else "pending",
        })
        if effective_index is None:
            effective_index = index
            effective_value = hit[0]
            effective_scope = scope_label(kind, sid)
    if effective_index is None:
        effective_value = meta.default_value
        effective_scope = _BUILTIN
    return {
        "key": key,
        "value_type": meta.value_type,
        "inheritable": meta.inheritable,
        "effective_value": effective_value,
        "effective_scope": effective_scope,
        "default_value": meta.default_value,
        "pending_changes": sum(1 for level in levels
                               if level["state"] == "pending"),
        "levels": levels,
    }


__all__ = ["resolve", "effective_report", "scope_label"]
