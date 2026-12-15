"""插件 Action 边界：AI 与记忆（ai / memory）。

从 PluginManager._run_action 抽出的 ai_chat / mem_* / get_memory / write_memory 分支。
AI 调用走宿主注入的 ai_client（与主对话共用额度）；记忆写入强制过安全校验（防注入）。

行为与抽取前逐字一致：依赖缺失、内容被安全策略拒绝一律显式返回错误。
"""
from typing import Any, Dict

from src.core.sanitizer import validate_memory_content
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class AiMemoryActionsMixin:
    """AI 与记忆动作（宿主需提供 self._ai_client / self.memory_manager）。"""

    async def _act_ai_chat(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_message = str(payload.get("message") or "")[:2000]
        if not user_message:
            return {"ok": False, "error": "ai_chat 需要 message"}
        if self._ai_client is None:
            return {"ok": False, "error": "ai_chat 不可用（未注入 ai_client）"}
        try:
            reply = await self._ai_client.chat_once(
                user_message=user_message, context="", custom_prompt=(
                    str(payload.get("system") or "")[:1000] or ""))
            return {"ok": True, "reply": str(reply or "")[:3000]}
        except Exception as e:  # noqa: BLE001 - AI 失败按错误回传
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def _act_mem_update(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_id, group_id = payload.get("user_id"), payload.get("group_id")
        key = str(payload.get("key") or "")
        if not user_id or not group_id or not key or self.memory_manager is None:
            return {"ok": False, "error": "mem_update 需要 user_id/group_id/key（或 memory 不可用）"}
        value = str(payload.get("value") or "")[:2000]
        safe = validate_memory_content(value)
        if safe is None:
            return {"ok": False, "error": "记忆内容被安全策略拒绝（防注入）"}
        await self.memory_manager.update_memory(int(user_id), int(group_id), key, safe)
        return {"ok": True, "key": key}

    async def _act_mem_clear(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_id, group_id = payload.get("user_id"), payload.get("group_id")
        if not user_id or not group_id or self.memory_manager is None:
            return {"ok": False, "error": "mem_clear 需要 user_id/group_id（或 memory 不可用）"}
        count = await self.memory_manager.clear_user_memory(int(user_id), int(group_id))
        return {"ok": True, "cleared": count}

    async def _act_get_memory(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_id = payload.get("user_id")
        group_id = payload.get("group_id")
        if not user_id or not group_id or self.memory_manager is None:
            return {"ok": False, "error": "get_memory 需要 user_id 与 group_id（或 memory 不可用）"}
        mem = self.memory_manager.get_user_memory(int(user_id), int(group_id))
        if not isinstance(mem, dict):
            return {"ok": False, "error": "memory 不可用"}
        return {"ok": True, "memory": mem}

    async def _act_write_memory(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        user_id = payload.get("user_id")
        group_id = payload.get("group_id")
        content = str(payload.get("content") or "")[:500]
        if not user_id or not group_id or not content or self.memory_manager is None:
            return {"ok": False, "error": "write_memory 需要 user_id/group_id/content"}
        safe = validate_memory_content(content)
        if safe is None:
            return {"ok": False, "error": "记忆内容被安全策略拒绝（防注入）"}
        await self.memory_manager.append_memory_text(
            int(user_id), int(group_id), safe, source_user=int(user_id),
            source_group=int(group_id), source_message_id=0, confidence="plugin")
        return {"ok": True}

