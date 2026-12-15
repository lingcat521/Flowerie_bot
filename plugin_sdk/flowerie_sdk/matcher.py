"""插件侧 Matcher 装饰器：收集元数据（JSON 可序列化），上报主进程注册。

优先级规则（与主进程一致，见 docs/reference/sdk.md）：数字大者先匹配；
block=True 命中后阻断同插件后续 Matcher。
"""
import inspect
import re
from typing import Any, Callable, Dict, List

MATCHER_ATTR = "__flowerie_matchers__"


def command(name: str, /, **kw) -> Callable:
    return _mk("command", name, **kw)


def keyword(text: str, /, **kw) -> Callable:
    return _mk("keyword", text, **kw)


def regex(pattern: str, /, **kw) -> Callable:
    return _mk("regex", pattern, **kw)


def prefix(text: str, /, **kw) -> Callable:
    return _mk("prefix", text, **kw)


def exact(text: str, /, **kw) -> Callable:
    return _mk("exact", text, **kw)


def _merge_and(left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    """AND 合并两份条件；键冲突时保留为 all_of（不静默覆盖任一条件）。"""
    if not left:
        return dict(right)
    if not right:
        return dict(left)
    if set(left).isdisjoint(right):
        return {**left, **right}
    return {"all_of": [dict(left), dict(right)]}


class _Rule(dict):
    """Rule 条件 dict（可 JSON 序列化）；支持 r1 + r2 做 AND 合并。"""

    def __add__(self, other):
        if not isinstance(other, dict):
            return NotImplemented
        return _Rule(_merge_and(_normalize_rule(self), _normalize_rule(other)))


def _normalize_rule(value: Any) -> Dict[str, Any]:
    """展开 rule() 的 {"conditions": {...}} 包装并递归规范化组合器。"""
    if not isinstance(value, dict):
        raise TypeError(f"rule 必须是 dict（rule(...) / rule_or(...) 的结果），收到: {type(value).__name__}")
    out: Dict[str, Any] = {}
    if "conditions" in value:
        nested = value.get("conditions")
        if not isinstance(nested, dict):
            raise TypeError("rule.conditions 必须是 dict")
        out = _merge_and(out, _normalize_rule(nested))
    for key, item in value.items():
        if key == "conditions":
            continue
        if key in ("any_of", "all_of"):
            if not isinstance(item, (list, tuple)):
                raise TypeError(f"rule.{key} 必须是规则列表")
            out[key] = [_normalize_rule(sub) for sub in item]
        elif key == "not":
            out["not"] = _normalize_rule(item)
        else:
            out[key] = item
    return out


def rule_or(*rules):
    """组合器：任一规则匹配即命中（any_of；每个元素是 rule(...) 或条件 dict）。"""
    return _Rule({"any_of": [_normalize_rule(r) for r in rules]})


def rule_all(*rules):
    """组合器：全部规则匹配才命中（all_of）。"""
    return _Rule({"all_of": [_normalize_rule(r) for r in rules]})


def rule_not(rule_):
    """组合器：取反（not；传入规则/条件 dict）。"""
    return _Rule({"not": _normalize_rule(rule_)})


def rule(**conditions) -> Dict[str, Any]:
    """Rule 条件：is_group/is_private/is_bot_admin/is_bot_owner/
    is_group_admin/is_group_owner/user_id/group_id/文本条件（service 端求值）/自定义谓词。"""
    return _Rule(conditions)


_REQUIRE_MAP = {
    "group_admin": {"is_group_admin": True},
    "group_owner": {"is_group_owner": True},
    "bot_admin": {"is_bot_admin": True},
    "bot_owner": {"is_bot_owner": True},
}


class _RequirePermission(_Rule):
    """同时可作装饰器与 rule= 条件的权限门（主进程按 Rule 过滤，无法绕过）。"""

    def __init__(self, kind: str):
        super().__init__(dict(_REQUIRE_MAP[kind]))
        self.kind = kind

    def __call__(self, func: Callable) -> Callable:
        existing = list(getattr(func, MATCHER_ATTR, []))
        for m in existing:  # require 在 @command 下方（先收集后补齐）
            m["rule"] = _merge_and(_normalize_rule(m.get("rule", {})), dict(self))
        if not existing:    # require 在 @command 上方——标记，_mk 收集时合并
            setattr(func, "__flowerie_require_perm__", self.kind)
        return func


def require_permission(kind: str):
    """权限门装饰器（与 @command 任意顺序组合）或 rule= 条件：

    @command("ban")
    @require_permission("group_admin")        # 仅群管理/群主可触发
    async def ban(event): ...

    或（等价）
    @command("ban", rule=require_permission("group_admin"))
    ...
    主进程按 Rule 过滤，不通过的 handler 不会触发。
    """
    if kind not in _REQUIRE_MAP:
        raise ValueError(f"require_permission 不支持的权限类型: {kind}（支持: {', '.join(_REQUIRE_MAP)}）")
    return _RequirePermission(kind)


def _conds(fn):
    rp = getattr(fn, "__flowerie_require_perm__", None)
    return _REQUIRE_MAP.get(rp, {}) if rp else {}


def _mk(kind: str, pattern: Any, **kw) -> Callable:
    def wrap(func: Callable) -> Callable:
        matcher = {
            "kind": kind, "pattern": str(pattern), "priority": int(kw.get("priority", 0)),
            "block": bool(kw.get("block", False)),
            "name": str(kw.get("name") or func.__name__),
        }
        r = kw.get("rule")
        if r is not None:
            matcher["rule"] = _normalize_rule(r)
        extra = _conds(func)
        if extra:
            matcher["rule"] = _merge_and(_normalize_rule(matcher.get("rule", {})), extra)
        existing = list(getattr(func, MATCHER_ATTR, []))
        existing.append(matcher)
        setattr(func, MATCHER_ATTR, existing)
        return func
    return wrap


def collect(func) -> List[Dict[str, Any]]:
    return list(getattr(func, MATCHER_ATTR, []))


def has_callable_rule(value: Any) -> bool:
    """规则里是否含必须在本进程求值的可调用谓词（无法 JSON 传给主进程）。"""
    if isinstance(value, dict):
        return any(has_callable_rule(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_callable_rule(item) for item in value)
    return callable(value)


def _strip_callables(cond: Dict[str, Any]) -> Dict[str, Any]:
    """去掉本地可调用谓词，得到主进程可求值的超集条件（宁可多投递，不能漏投递）。"""
    out: Dict[str, Any] = {}
    for key, item in cond.items():
        if key == "conditions":
            if isinstance(item, dict):
                out = _merge_and(out, _strip_callables(item))
            continue
        if key in ("any_of", "all_of"):
            if not isinstance(item, (list, tuple)):
                out[key] = item
                continue
            if not item:
                out[key] = []
                continue
            branches: List[Any] = []
            always_true = False
            for sub in item:
                if not isinstance(sub, dict):
                    branches.append(sub)
                    continue
                stripped = _strip_callables(sub)
                if key == "any_of":
                    if not stripped:
                        always_true = True
                        break
                    branches.append(stripped)
                elif stripped:
                    branches.append(stripped)
            if key == "any_of":
                if not always_true:
                    out[key] = branches
            elif branches:
                out[key] = branches
            continue
        if key == "not":
            if isinstance(item, dict):
                if has_callable_rule(item):
                    continue  # NOT(P) 无法用超集表达：去掉约束，交给本地精确求值
                out["not"] = _strip_callables(item)
            elif not callable(item):
                out["not"] = item
            continue
        if callable(item):
            continue
        out[key] = item
    return out


def transport_rule(rule_value: Any) -> Dict[str, Any]:
    """把含可调用谓词的规则转成可 JSON 序列化的主进程规则（保守超集）。"""
    return _strip_callables(_normalize_rule(rule_value))


def _text_value(event) -> str:
    return str(getattr(event, "text", "") or "")


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _matches_conditions(conditions: Any, event, bot) -> bool:
    if not isinstance(conditions, dict):
        return False
    for key, value in conditions.items():
        if key == "conditions":
            if not await _matches_conditions(value, event, bot):
                return False
        elif key == "any_of":
            if not isinstance(value, (list, tuple)) or not value:
                return False
            matched = False
            for sub in value:
                if isinstance(sub, dict) and await _matches_conditions(sub, event, bot):
                    matched = True
                    break
            if not matched:
                return False
        elif key == "all_of":
            if not isinstance(value, (list, tuple)) or not value:
                return False
            for sub in value:
                if not isinstance(sub, dict) or not await _matches_conditions(sub, event, bot):
                    return False
        elif key == "not":
            if await _matches_conditions(value, event, bot):
                return False
        elif key == "is_group":
            if bool(getattr(event, "is_group", False)) != bool(value):
                return False
        elif key == "is_private":
            if bool(getattr(event, "is_private", False)) != bool(value):
                return False
        elif key == "user_id":
            if str(getattr(event, "user_id", None)) != str(value):
                return False
        elif key == "group_id":
            if str(getattr(event, "group_id", None)) != str(value):
                return False
        elif key in ("is_group_admin", "is_group_owner", "is_bot_admin", "is_bot_owner"):
            method = {"is_group_admin": "is_group_admin", "is_group_owner": "is_group_owner",
                      "is_bot_admin": "is_admin", "is_bot_owner": "is_owner"}[key]
            fn = getattr(bot, method, None) if bot is not None else None
            if fn is None:
                return False
            try:
                if key in ("is_group_admin", "is_group_owner"):
                    actual = await _maybe_await(fn(getattr(event, "group_id", None),
                                                   getattr(event, "user_id", None)))
                else:
                    actual = await _maybe_await(fn(event))
            except Exception:  # noqa: BLE001 - 角色查询失败按不满足处理
                return False
            if bool(actual) != bool(value):
                return False
        elif key == "text_contains":
            if str(value) not in _text_value(event):
                return False
        elif key == "text_prefix":
            if not _text_value(event).startswith(str(value)):
                return False
        elif key == "text_exact":
            if _text_value(event) != str(value):
                return False
        elif key == "text_suffix":
            if not _text_value(event).endswith(str(value)):
                return False
        elif key == "text_regex":
            try:
                if re.search(str(value)[:200], _text_value(event)) is None:
                    return False
            except re.error:
                return False
        elif key == "args":
            continue
        elif key == "command":
            import shlex
            text = _text_value(event).strip()
            try:
                parts = shlex.split(text) if text else []
            except ValueError:
                return False
            if not parts:
                return False
            wanted = str(value)
            if parts[0].lstrip("/!.") not in {wanted, wanted.lstrip("/!.")}:
                return False
        else:
            if not callable(value):
                return False
            try:
                result = await _maybe_await(value(event, bot))
            except Exception:  # noqa: BLE001 - 谓词异常按不匹配处理
                return False
            if not result:
                return False
    return True


async def amatches_local(rule_value: Any, event, bot=None) -> bool:
    """在插件进程内求值完整规则（包含可调用谓词；支持 async 谓词与组合器）。"""
    return await _matches_conditions(rule_value, event, bot)
