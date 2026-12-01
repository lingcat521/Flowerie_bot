"""插件 Action 边界：群管理（permission）。

从 PluginManager._run_action 抽出的「群/成员查询 + 群管理操作 + 入群申请审批」分支。
这些动作都会触碰他人的群内状态（禁言/踢人/设管理），因此归 permission 边界：
调用前已由 PermissionManager 校验 group_admin 等权限，这里只负责参数校验与执行。

行为与抽取前逐字一致：sender 缺失、参数缺失一律显式拒绝，绝不静默降级。
"""
from typing import Any, Dict

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class GroupAdminActionsMixin:
    """群管理动作（宿主需提供 self.sender / self._state_lookup）。"""

    async def _act_get_group(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id = payload.get("group_id")
        if not group_id:
            return {"ok": False, "error": "get_group 需要 group_id"}
        info = self._state_lookup("group", int(group_id)) or {}
        return {"ok": True, "group_id": int(group_id), "info": info}

    async def _act_get_group_info(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id = payload.get("group_id")
        if not group_id:
            return {"ok": False, "error": "get_group_info 需要 group_id"}
        info = self._state_lookup("group", int(group_id)) or {}
        return {"ok": True, "group_id": int(group_id), "info": info}

    async def _act_get_user(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_id = payload.get("user_id")
        if not user_id:
            return {"ok": False, "error": "get_user 需要 user_id"}
        info = self._state_lookup("user", int(user_id)) or {}
        return {"ok": True, "user_id": int(user_id), "info": info}

    async def _act_get_group_member(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id, user_id = payload.get("group_id"), payload.get("user_id")
        if not group_id or not user_id or self.sender is None:
            return {"ok": False, "error": "get_group_member 需要 group_id 与 user_id（或 sender 不可用）"}
        return await self.sender.get_group_member_info(int(group_id), int(user_id))

    async def _act_get_group_members(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id = payload.get("group_id")
        if not group_id or self.sender is None:
            return {"ok": False, "error": "get_group_members 需要 group_id（或 sender 不可用）"}
        return await self.sender.get_group_member_list(int(group_id))

    async def _act_group_ban(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id, user_id = payload.get("group_id"), payload.get("user_id")
        duration = int(payload.get("duration") or 0)
        if not group_id or not user_id or self.sender is None:
            return {"ok": False, "error": "group_ban 需要 group_id 与 user_id（或 sender 不可用）"}
        if duration < 0 or duration > 30 * 24 * 3600:
            return {"ok": False, "error": "group_ban duration 0~2592000 秒"}
        ok = await self.sender.set_group_ban(int(group_id), int(user_id), duration)
        return {"ok": ok, "group_id": int(group_id), "user_id": int(user_id), "duration": duration}

    async def _act_group_kick(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id, user_id = payload.get("group_id"), payload.get("user_id")
        reject_add = bool(payload.get("reject_add", False))
        if not group_id or not user_id or self.sender is None:
            return {"ok": False, "error": "group_kick 需要 group_id 与 user_id（或 sender 不可用）"}
        ok = await self.sender.set_group_kick(int(group_id), int(user_id), reject_add)
        return {"ok": ok, "group_id": int(group_id), "user_id": int(user_id)}

    async def _act_group_admin(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id, user_id = payload.get("group_id"), payload.get("user_id")
        enable = bool(payload.get("enable", False))
        if not group_id or not user_id or self.sender is None:
            return {"ok": False, "error": "group_admin 需要 group_id 与 user_id（或 sender 不可用）"}
        ok = await self.sender.set_group_admin(int(group_id), int(user_id), enable)
        return {"ok": ok, "group_id": int(group_id), "user_id": int(user_id), "enable": enable}

    async def _act_is_role(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        """is_group_admin / is_group_owner：查成员角色并比对。"""
        group_id, user_id = payload.get("group_id"), payload.get("user_id")
        if not group_id or not user_id or self.sender is None:
            return {"ok": False, "error": f"{action_type} 需要 group_id 与 user_id（或 sender 不可用）"}
        info = await self.sender.get_group_member_info(int(group_id), int(user_id))
        role = str((info or {}).get("role") or "member")
        wanted = "owner" if action_type == "is_group_owner" else ("owner", "admin")
        return {"ok": True, "result": role in wanted}

    async def _act_handle_request(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        """handle_friend_request / handle_group_request：审批好友或入群申请。"""
        flag = str(payload.get("flag") or "")
        approve = bool(payload.get("approve", False))
        if not flag or self.sender is None:
            return {"ok": False, "error": f"{action_type} 需要 flag（或 sender 不可用）"}
        if action_type == "handle_friend_request":
            ok = await self.sender.set_friend_add_request(flag, approve, str(payload.get("remark") or ""))
        else:
            ok = await self.sender.set_group_add_request(flag, approve, str(payload.get("reason") or ""))
        return {"ok": ok, "flag": flag, "approve": approve}
