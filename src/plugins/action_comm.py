"""插件 Action 边界：消息下行（comm）。

从 PluginManager._run_action 抽出的「发送 / 撤回 / 读取消息」分支。
归属 comm 边界（与 src/plugins/comm.py 的插件间通信区分：这里是插件→QQ 的下行出口）。

行为与抽取前逐字一致：任何校验失败都返回 {"ok": False, "error": ...}，
绝不抛异常给调用方；sender 缺失一律显式拒绝，不静默降级。
"""
from typing import Any, Dict

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class SendActionsMixin:
    """消息下行动作（宿主需提供 self.sender / self._sent_message_ids）。"""

    async def _act_send(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        """send_message / send_private_message / send_reply 三者共用。

        message 支持 str（含 [CQ:...]）或 OneBot 段数组 list。
        """
        group_id = payload.get("group_id")
        user_id = payload.get("user_id")
        message = payload.get("message")
        reply_id = payload.get("reply_id")
        if action_type == "send_private_message":
            target, target_id = "private", user_id
        else:
            target, target_id = "group", group_id
        if not target_id or not message:
            return {"ok": False, "error": f"{action_type} 需要目标与 message"}
        if self.sender is None:
            return {"ok": False, "error": "sender 未注入（不可用）"}
        result = await self.sender.send_msg_raw(target, int(target_id), message, reply_id=reply_id)
        if isinstance(message, str):
            result.setdefault("raw_text", str(message)[:2000])
        if result.get("ok") and result.get("message_id"):
            self._sent_message_ids.append(int(result["message_id"]))
            if len(self._sent_message_ids) > 200:  # 只保留最近 200 条（撤回窗口）
                self._sent_message_ids = self._sent_message_ids[-200:]
        return {"ok": bool(result.get("ok")), "target": target, "target_id": int(target_id),
                "message_id": result.get("message_id"),
                "raw_text": result.get("raw_text", str(message)[:2000] if isinstance(message, str) else "")}

    async def _act_delete_message(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        """撤回：只允许撤回本 bot 发送过（且由本实例记录）的消息。"""
        message_id = payload.get("message_id")
        if message_id is None:
            return {"ok": False, "error": "delete_message 需要 message_id"}
        if int(message_id) not in self._sent_message_ids:
            return {"ok": False, "denied": True,
                    "error": "只能撤回本 bot 发送的消息（message_id 未被记录）"}
        if self.sender is None:
            return {"ok": False, "error": "sender 未注入（不可用）"}
        ok = await self.sender.delete_msg(int(message_id))
        if ok:
            try:
                self._sent_message_ids.remove(int(message_id))
            except ValueError:
                pass
        return {"ok": ok, "message_id": int(message_id)}

    async def _act_get_message(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        message_id = payload.get("message_id")
        if message_id is None or self.sender is None:
            return {"ok": False, "error": "get_message 需要 message_id（或 sender 不可用）"}
        return await self.sender.get_msg(int(message_id))

    async def _act_get_group_history(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        group_id = payload.get("group_id")
        count = int(payload.get("count") or 15)
        if not group_id or self.sender is None:
            return {"ok": False, "error": "get_group_history 需要 group_id（或 sender 不可用）"}
        return await self.sender.get_group_msg_history(int(group_id), count)

    async def _act_get_context(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        """群上下文：最近 10 条（与主进程上下文同理的轻量版）。"""
        group_id = payload.get("group_id")
        if not group_id or self.sender is None:
            return {"ok": False, "error": "get_context 需要 group_id（或 sender 不可用）"}
        return await self.sender.get_group_msg_history(int(group_id), 10)
