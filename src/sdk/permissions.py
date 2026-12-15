"""统一权限抽象：user / group_member / group_admin / group_owner / bot_admin / bot_owner。

- bot_admin / bot_owner：复用 Flowerie 现有 ADMIN_QQ_IDS 配置（唯一权威，不重复实现）；
  owner 与 admin 同源（文档明确：bot 层仅有 admin 一级，owner 语义相同）
- group_admin / group_owner：经 BotAdapter 查询群成员角色（OneBot group member role）
- require_permission(kind)：装饰器，检查失败抛 BotPermissionError
"""
import functools
import inspect
from typing import Callable

from src.sdk.errors import BotPermissionError

VALID_KINDS = ("user", "group_member", "group_admin", "group_owner", "bot_admin", "bot_owner")


class PermissionChecker:
    """角色检查器（async；复用 config.admin 与 adapter 查询）。"""

    def __init__(self, config=None, bot=None, adapter=None):
        self._config = config
        self._bot = bot
        self._adapter = adapter

    @property
    def bot_admins(self):
        ids = getattr(self._config, "ADMIN_QQ_IDS", None) if self._config is not None else None
        return set(ids or [])

    async def check(self, event, kind: str) -> bool:
        """检查 event 主体是否具备 kind 角色。kind 非法一律 False。"""
        if kind not in VALID_KINDS:
            return False
        if event is None:
            return False
        user_id = event.user_id
        if user_id is None:
            return False
        if kind in ("user", "group_member"):
            return True  # QQ 用户存在即成立；群成员存在性由事件上下文保证
        if kind in ("bot_admin", "bot_owner"):
            return str(user_id) in {str(a) for a in self.bot_admins}
        if kind in ("group_admin", "group_owner"):
            adapter = self._adapter or getattr(self._bot, "_adapter", None)
            if event.group_id is None:
                return False
            if adapter is None:
                return False
            try:
                member = await adapter.get_group_member(event.group_id, user_id)
            except Exception:  # noqa: BLE001 - 查询失败按非管理员处理
                return False
            role = str((member or {}).get("role") or "member")
            return role == "owner" if kind == "group_owner" else role in ("owner", "admin")
        return False


def _checker_from(candidate):
    """从 checker / bot 对象里解析出可用的权限检查器。"""
    if candidate is None:
        return None
    check = getattr(candidate, "check", None)
    if callable(check):
        return candidate
    perm = getattr(candidate, "_permission", None)
    if perm is not None and callable(getattr(perm, "check", None)):
        return perm
    return None


def require_permission(kind: str, *, checker=None) -> Callable:
    """装饰器：Matcher handler 前置权限检查（失败抛 BotPermissionError）。

    权限检查器按以下顺序解析：显式传入的 checker / handler 参数里的 bot / 事件
    绑定的 bot（BotEvent._bot）/ 事件自身带有的 _permission。任何一步都解析不到
    checker，或 event 为空时按拒绝处理（fail-closed，绝不静默放行）。
    """
    if kind not in VALID_KINDS:
        raise ValueError(f"require_permission 不支持的权限类型: {kind}（支持: {', '.join(VALID_KINDS)}）")

    def wrap(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapped(*args, **kwargs):
            event = kwargs.get("event")
            if event is None and args:
                event = args[0]
            candidates = [checker, kwargs.get("checker"), kwargs.get("bot"),
                          getattr(event, "_bot", None) if event is not None else None]
            candidates.extend(args[1:])
            resolved = None
            for candidate in candidates:
                resolved = _checker_from(candidate)
                if resolved is not None:
                    break
            if resolved is None or event is None:
                raise BotPermissionError(f"权限检查不可用（{kind}）：缺少事件或 bot/权限检查器")
            allowed = await resolved.check(event, kind)
            if not allowed:
                raise BotPermissionError(f"权限不足：需要 {kind}")
            result = func(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

        wrapped.__flowerie_permission__ = kind
        return wrapped

    return wrap
