import asyncio
from pathlib import Path

import aiohttp

from src.config import Settings
from src.transport.action_channels import make_action_channel
from src.utils.file_source import has_scheme, to_uri_source
from src.utils.logging_setup import get_logger
from src.utils.metrics import registry

logger = get_logger(__name__)

_M_SEND_FAIL = registry.counter("message_send_failure_total", "消息发送失败次数（按目标类型）", ["target"])


class Sender:
    def __init__(self, config: Settings, ws_sender=None, channel_factory=make_action_channel,
                 outgoing_adapter=None):
        # channel_factory: (config, session, ws_sender) -> 动作通道。默认用 transport 层实现，可注入替换（组合根 / 测试）。
        # 依赖方向：services -> transport（冻结层规则只禁 services 反向依赖 adapters；见 ADR-001）。
        # outgoing_adapter: 出站段收敛器，**由组合根注入**（main.py 用 src/adapters/outgoing.py 构造）——
        # 服务层因此不需要 import adapters；None（默认）= 原样发送，行为与历史完全一致。
        self._outgoing_adapter = outgoing_adapter
        self.config = config
        self.session: aiohttp.ClientSession = None
        # WS 发送通道（SEND_VIA_WS=true 时生效）：async (action, params) -> dict
        self._ws_sender = ws_sender
        self._channel_factory = channel_factory
        # 动作通道（transport 层）：协议开关只在那一边读取（Gate B/O）
        self._channel = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        self._channel = None
        self._ensure_channel()
        return self

    def bind_ws_sender(self, ws_sender) -> None:
        """Re-select the action channel after the reverse WS server is wired."""
        self._ws_sender = ws_sender
        self._channel = None

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()

    async def close(self):
        if self.session:
            await self.session.close()

    def _headers(self) -> dict:
        """OneBot HTTP API 无鉴权头（token 在 URL/底座层）；图片发送与 _post 同策略。"""
        return {}

    def _ensure_channel(self):
        """懒建动作通道；工厂由组合根注入（缺失即报错，不静默降级）。"""
        if self._channel is None:
            if self._channel_factory is None:
                raise RuntimeError(
                    "Sender 缺少 channel_factory（默认应为 transport.make_action_channel）")
            self._channel = self._channel_factory(self.config, self.session, self._ws_sender)
        return self._channel

    def _prepare_outgoing(self, segments: list, *, is_group: bool) -> list:
        """按注入的客户端档案收敛出站段；未注入 → 原样返回（行为不变）。

        协议名从**通道名**推断（onebot-http / onebot-ws / milky-http），不在服务层出现任何客户端名。
        适配器抛异常时**不阻断发送**（原样发送 + 记错误日志）——兼容性收敛不该变成新的故障点。
        """
        if self._outgoing_adapter is None:
            return segments
        channel_name = str(getattr(self._ensure_channel(), "name", "") or "")
        protocol = "milky" if "milky" in channel_name else "onebot11"
        try:
            prepared, notes = self._outgoing_adapter(segments, is_group=is_group,
                                                     protocol=protocol)
        except Exception as e:  # noqa: BLE001
            logger.error("outgoing_adapter_failed err=%s", e,
                         extra={"event": "message_send_failed"})
            return segments
        if notes:
            logger.info("outgoing_adapter_notes count=%s reasons=%s", len(notes),
                        sorted({str(n.get("reason")) for n in notes}),
                        extra={"event": "message_send_started"})
        return prepared

    async def _post(self, endpoint: str, payload: dict, timeout: float = 10.0) -> dict:
        """统一出口：协议差异（OneBot HTTP / OneBot WS / Milky）全部在 Adapter 通道内（Gate B/O）。"""
        return await self._ensure_channel().post(endpoint, payload, timeout)

    async def call_api(self, endpoint: str, payload: dict, timeout: float = 10.0) -> dict:
        """通用协议调用（公开接口）：供 Adapter 层的资源取数等使用。

        与 `_post` 完全同路径（同一通道、同一协议映射），只是名字表达"这是给外部组合用的"。
        （Gate R：OneBot `/get_file`、Milky `get_resource_temp_url` 都经这里调用。）
        """
        return await self._post(endpoint, payload, timeout)

    async def send_group_message_with_image(self, group_id: int, text: str, image_path: str,
                                            retries: int = 2) -> bool:
        """发送文字 + 本地图片（段数组消息，OneBot11 image 段用 file:// 绝对路径）。"""
        if not image_path:
            return False
        segments = []
        if text and text.strip():
            segments.append({"type": "text", "data": {"text": text[: self._reply_limit()]}})
        source = str(image_path) if has_scheme(image_path) else Path(image_path).expanduser().resolve().as_uri()
        segments.append({"type": "image", "data": {"file": source}})
        segments = self._prepare_outgoing(segments, is_group=True)
        payload = {"group_id": group_id, "message": segments}
        logger.info("message_send_started group=%s image=%s", group_id, image_path,
                    extra={"event": "message_send_started"})
        # 统一入口（任务书 §13）：WS / HTTP / Milky 由 _post 内部分流；
        # Milky 模式自动映射到 send_group_message 并带 Bearer
        for attempt in range(max(1, retries + 1)):
            try:
                res = await self._post("send_group_msg", payload, timeout=10.0)
                if res.get("ok"):
                    logger.info("message_send_finished group=%s", group_id,
                                extra={"event": "message_send_finished"})
                    return True
                logger.error("message_send_failed group=%s err=%s", group_id, res.get("error"),
                             extra={"event": "message_send_failed"})
            except Exception as e:
                logger.error("message_send_failed group=%s err=%s", group_id, e,
                             extra={"event": "message_send_failed"})
            _M_SEND_FAIL.inc({"target": "group"})
            if attempt < retries:
                logger.info("Send retry in 2s... (%s/%s)", attempt + 1, retries)
                await asyncio.sleep(2)
        return False

    def _reply_limit(self) -> int:
        """Single-message cap: MAX_REPLY_LENGTH only.

        Fragment splitting now happens entirely in reply_parser (under/over
        thresholds), so the sender no longer re-cuts fragments.
        """
        return int(getattr(self.config, "MAX_REPLY_LENGTH", 40) or 40)

    async def send_business_text(self, target: int, text: str, *, private: bool) -> bool:
        """Send one plain-text receipt. Never truncate IDs to the conversational style limit."""
        if not text or len(text) > 1200:
            return False
        endpoint, field = ("send_private_msg", "user_id") if private else ("send_group_msg", "group_id")
        segments = [{"type": "text", "data": {"text": text}}]
        result = await self._post(endpoint, {field: target, "message": self._prepare_outgoing(
            segments, is_group=not private)}, timeout=10.0)
        return bool(result.get("ok"))

    async def send_group_message(self, group_id: int, message: str, retries: int = 2) -> bool:
        if not message:
            return False
        limit = self._reply_limit()
        if len(message) > limit:
            message = message[:limit] + "..."
        payload = {"group_id": group_id, "message": message}
        logger.info("message_send_started group=%s", group_id, extra={"event": "message_send_started"})
        # 统一入口（任务书 §13）：WS / HTTP / Milky 由 _post 内部分流；
        # Milky 模式自动映射到 send_group_message 并带 Bearer
        for attempt in range(max(1, retries + 1)):
            try:
                res = await self._post("send_group_msg", payload, timeout=10.0)
                if res.get("ok"):
                    logger.info("message_send_finished group=%s", group_id,
                                extra={"event": "message_send_finished"})
                    return True
                logger.error("message_send_failed group=%s err=%s", group_id, res.get("error"),
                             extra={"event": "message_send_failed"})
            except Exception as e:
                logger.error("message_send_failed group=%s err=%s", group_id, e,
                             extra={"event": "message_send_failed"})
            _M_SEND_FAIL.inc({"target": "group"})
            if attempt < retries:
                logger.info("Send retry in 2s... (%s/%s)", attempt + 1, retries)
                await asyncio.sleep(2)
        return False

    async def send_msg_raw(self, target: str, target_id: int, message,
                           reply_id=None, retries: int = 2) -> dict:
        """通用发送（OneBot11 段数组 / CQ 码字符串；回复自动加 reply 段）。

        - target: group / private
        - message: str（含 [CQ:...] 由 NapCat 解析）或 list（OneBot 段数组，
          如 [{"type":"image","data":{"file": ...}}]）——插件由此获得图片/视频/语音/文件/at 等能力
        - reply_id: 若提供，自动在最前插入 reply 段（引用回复）
        返回 {"ok": bool, "message_id": int|None}（message_id 供 delete_message 撤回）。
        """
        if not message:
            return {"ok": False, "message_id": None}
        if isinstance(message, str):
            message = message[:4000]
        segments = []
        if reply_id is not None:
            segments.append({"type": "reply", "data": {"id": int(reply_id)}})
        if isinstance(message, list):
            segments.extend(message[:40])
        else:
            segments.append({"type": "text", "data": {"text": str(message)}})
        segments = self._prepare_outgoing(segments, is_group=(target == "group"))
        # 统一入口：Milky 模式自动映射动作名 + Bearer；WS/HTTP 也在这里分流（任务书 §13）
        endpoint = "send_group_msg" if target == "group" else "send_private_msg"
        payload = {"group_id": target_id, "message": segments} if target == "group" \
            else {"user_id": target_id, "message": segments}
        for attempt in range(max(1, retries + 1)):
            try:
                res = await self._post(endpoint, payload, timeout=10.0)
                if res.get("ok"):
                    _data = res.get("data")
                    _data = _data if isinstance(_data, dict) else {}
                    # Milky 发送结果只有 message_seq（SendGroupMessageHandler.cs L41 的 Result
                    # 字段是 MessageSeq），OneBot 只有 message_id —— 两者都取，缺一不可
                    mid = _data.get("message_id")
                    if mid is None:
                        mid = _data.get("message_seq")
                    logger.info("message_send_finished target=%s id=%s", target, mid,
                                extra={"event": "message_send_finished"})
                    return {"ok": True, "message_id": mid}
                logger.error("message_send_failed target=%s err=%s", target, res.get("error"),
                             extra={"event": "message_send_failed"})
            except Exception as e:
                logger.error("message_send_failed target=%s err=%s", target, e,
                             extra={"event": "message_send_failed"})
            if attempt < retries:
                await asyncio.sleep(2)
        return {"ok": False, "message_id": None}

    async def delete_msg(self, message_id: int, scope: str = "group") -> bool:
        """撤回消息：OneBot /delete_msg 与 Milky recall_* 的差异在 Adapter 通道内处理。"""
        return await self._ensure_channel().recall(message_id, scope)

    async def get_msg(self, message_id: int) -> dict:
        """消息详情（OneBot11 /get_msg）。裁剪为最小字段：text/user/time/segments 摘要。"""
        try:
            async with self.session.post(
                    f"{self.config.HTTP_API_BASE}/get_msg",
                    json={"message_id": int(message_id)},
                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
                d = data.get("data", {}) if data.get("retcode") == 0 else {}
                return {"ok": bool(d), "message_id": int(message_id),
                        "user_id": d.get("user_id"), "time": d.get("time"),
                        "text": str(d.get("raw_message") or "")[:2000]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def get_group_msg_history(self, group_id: int, count: int = 15) -> dict:
        """群最近消息（NapCat 扩展 /get_group_msg_history）。裁剪为最小字段，最多 count 条。"""
        count = max(1, min(int(count or 15), 20))
        try:
            async with self.session.post(
                    f"{self.config.HTTP_API_BASE}/get_group_msg_history",
                    json={"group_id": int(group_id), "count": count},
                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
                items = data.get("data", {}).get("messages") if data.get("retcode") == 0 else []
                if not isinstance(items, list):
                    return {"ok": False, "error": "服务端不支持 get_group_msg_history"}
                out = [{"message_id": m.get("message_id"), "user_id": m.get("user_id"),
                        "time": m.get("time"),
                        "text": str(m.get("raw_message") or "")[:2000]} for m in items]
                return {"ok": True, "messages": out[:count]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def get_group_member_info(self, group_id: int, user_id: int) -> dict:
        """群成员详情（OneBot11 /get_group_member_info），裁剪为角色/名片/昵称/QQ。"""
        try:
            async with self.session.post(
                    f"{self.config.HTTP_API_BASE}/get_group_member_info",
                    json={"group_id": int(group_id), "user_id": int(user_id)},
                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
                d = data.get("data", {}) if data.get("retcode") == 0 else {}
                if not d:
                    return {"ok": False, "error": "成员信息不可用"}
                return {"ok": True, "group_id": int(group_id), "user_id": int(user_id),
                        "role": d.get("role", "member"),            # owner/admin/member
                        "card": str(d.get("card") or "")[:50],
                        "nickname": str(d.get("nickname") or "")[:50],
                        "join_time": d.get("join_time"), "last_sent_time": d.get("last_sent_time"),
                        "title": str(d.get("title") or "")[:30]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def get_group_member_list(self, group_id: int) -> dict:
        """群成员列表（OneBot11 /get_group_member_list），裁剪为最小字段。"""
        try:
            async with self.session.post(
                    f"{self.config.HTTP_API_BASE}/get_group_member_list",
                    json={"group_id": int(group_id)},
                    timeout=aiohttp.ClientTimeout(total=15)) as resp:
                data = await resp.json()
                items = data.get("data", []) if data.get("retcode") == 0 else []
                if not isinstance(items, list) or not items:
                    return {"ok": False, "error": "成员列表不可用（检查权限/平台支持）"}
                out = [{"user_id": m.get("user_id"), "role": m.get("role", "member"),
                        "card": str(m.get("card") or "")[:50], "nickname": str(m.get("nickname") or "")[:50]}
                       for m in items]
                return {"ok": True, "group_id": int(group_id), "members": out}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def set_group_ban(self, group_id: int, user_id: int, duration_seconds: int) -> bool:
        """群禁言（OneBot11 /set_group_ban；duration=0 解除）。"""
        try:
            res = await self._post("set_group_ban", {"group_id": int(group_id), "user_id": int(user_id), "duration": max(0, int(duration_seconds))}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception:
            return False

    async def set_group_kick(self, group_id: int, user_id: int, reject_add: bool = False) -> bool:
        """移出群成员（OneBot11 /set_group_kick）。"""
        try:
            res = await self._post("set_group_kick", {"group_id": int(group_id), "user_id": int(user_id), "reject_add_request": bool(reject_add)}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception:
            return False

    async def set_group_admin(self, group_id: int, user_id: int, enable: bool) -> bool:
        """设为/取消管理员（OneBot11 /set_group_admin）。"""
        try:
            res = await self._post("set_group_admin", {"group_id": int(group_id), "user_id": int(user_id), "enable": bool(enable)}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception:
            return False

    async def set_friend_add_request(self, flag: str, approve: bool, remark: str = "") -> bool:
        """处理好友请求（OneBot11 /set_friend_add_request）。"""
        try:
            res = await self._post("set_friend_add_request", {"flag": str(flag), "approve": bool(approve), "remark": str(remark)[:30]}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception:
            return False

    async def set_group_add_request(self, flag: str, approve: bool, reason: str = "") -> bool:
        """处理加群请求（OneBot11 /set_group_add_request）。"""
        try:
            res = await self._post("set_group_add_request", {"flag": str(flag), "approve": bool(approve), "reason": str(reason)[:30]}, timeout=10.0)
            return bool(res.get("ok"))
        except Exception:
            return False

    # ---------- v1.5：Lagrange 全量 API 端点（OneBot11 标准优先；社区通用/Lagrange 扩展） ----------
    async def send_poke(self, group_id: int, user_id: int) -> dict:
        """戳一戳（群成员）。NapCat/Lagrange 均支持。"""
        return await self._post("/send_poke", {"group_id": int(group_id), "user_id": int(user_id)})

    async def set_react(self, message_id: int, react_type: int) -> dict:
        """消息表情回应（emoji id；NapCat/Lagrange 支持）。"""
        return await self._post("/set_react", {"message_id": int(message_id),
                                               "react_type": int(react_type), "message_seq": None})

    # ---------- v1.7.0 拉格朗日补齐：端点仅登记于此（语义层不感知端点名） ----------

    async def get_status(self) -> dict:
        """OneBot 标准：运行状态（版本/状态/在线）。"""
        return await self._post("/get_status", {})

    async def get_friend_msg_history(self, user_id: int, count: int = 20,
                                     message_id: int = 0) -> dict:
        """好友/私聊消息历史（拉格朗日/NapCat 扩展）。"""
        return await self._post("/get_friend_msg_history",
                                {"user_id": int(user_id), "count": int(count),
                                 "message_id": int(message_id)})

    async def send_group_forward_msg(self, group_id: int, messages: list) -> dict:
        """发送群合并转发消息（messages 为 [{name,uin,content}] 列表）。"""
        return await self._post("/send_group_forward_msg",
                                {"group_id": int(group_id), "messages": list(messages)})

    async def send_private_forward_msg(self, user_id: int, messages: list) -> dict:
        """发送私聊合并转发消息。"""
        return await self._post("/send_private_forward_msg",
                                {"user_id": int(user_id), "messages": list(messages)})

    async def get_essence_msg_list(self, group_id: int) -> dict:
        """群精华消息列表。"""
        return await self._post("/get_essence_msg_list", {"group_id": int(group_id)})

    async def get_group_honor_info(self, group_id: int, honor_type: str = "") -> dict:
        """群荣誉信息（honor_type: talkative/performer/legend/strong_newbie/emotion）。"""
        return await self._post("/get_group_honor_info",
                                {"group_id": int(group_id), "honor_type": str(honor_type)})

    async def delete_group_notice(self, group_id: int, notice_id: str) -> dict:
        """删除群公告（拉格朗日端点 _del_group_notice）。"""
        return await self._post("/_del_group_notice",
                                {"group_id": int(group_id), "notice_id": str(notice_id)})

    async def set_group_portrait(self, group_id: int, file: str) -> dict:
        """修改群头像（file 为本地路径/URI/base64；拉格朗日/NapCat 扩展）。

        同类 bug 修复（v2.10.1）：本地绝对路径归一成 file:// URI 再发——
        协议端上传器只认 URI，裸路径会被当非法来源（与 QQ空间图片同根因）。
        base64 裸串等其它形态原样透传（strict=False），不改变既有调用语义。
        """
        source = to_uri_source(file, strict=False)
        return await self._post("/set_group_portrait",
                                {"group_id": int(group_id), "file": source})

    async def create_group_file_folder(self, group_id: int, name: str) -> dict:
        """创建群文件文件夹。"""
        return await self._post("/create_group_file_folder",
                                {"group_id": int(group_id), "name": str(name)})

    async def delete_group_file(self, group_id: int, file_id: str, busid: int = 0) -> dict:
        """删除群文件。"""
        return await self._post("/delete_group_file",
                                {"group_id": int(group_id), "file_id": str(file_id),
                                 "busid": int(busid)})

    async def delete_group_folder(self, group_id: int, folder_id: str) -> dict:
        """删除群文件文件夹。"""
        return await self._post("/delete_group_folder",
                                {"group_id": int(group_id), "folder_id": str(folder_id)})

    async def move_group_file(self, group_id: int, file_id: str, busid: int = 0,
                              target_folder_id: str = "") -> dict:
        """移动群文件到目标文件夹。"""
        return await self._post("/move_group_file",
                                {"group_id": int(group_id), "file_id": str(file_id),
                                 "busid": int(busid), "target_folder_id": str(target_folder_id)})

    async def rename_group_file_folder(self, group_id: int, folder_id: str, name: str) -> dict:
        """重命名群文件文件夹。"""
        return await self._post("/rename_group_file_folder",
                                {"group_id": int(group_id), "folder_id": str(folder_id),
                                 "name": str(name)})

    async def get_group_info(self, group_id: int, no_cache: bool = False) -> dict:
        """群信息。"""
        return await self._post("/get_group_info",
                                {"group_id": int(group_id), "no_cache": bool(no_cache)})

    async def get_group_list(self, no_cache: bool = False) -> dict:
        """群列表。"""
        return await self._post("/get_group_list", {"no_cache": bool(no_cache)})

    async def friend_poke(self, user_id: int) -> dict:
        """私聊戳一戳（拉格朗日端点 friend_poke）。"""
        return await self._post("/friend_poke", {"user_id": int(user_id)})

    async def set_group_reaction(self, message_id: int, react_type: int,
                                 is_emoji_id: bool = False) -> dict:
        """消息回应（拉格朗日端点 set_group_reaction；与 set_react 参数同构便于回退）。"""
        return await self._post("/set_group_reaction",
                                {"message_id": int(message_id), "code": int(react_type),
                                 "is_emoji_id": bool(is_emoji_id), "message_seq": None})

    async def set_group_whole_ban(self, group_id: int, enable: bool) -> dict:
        return await self._post("/set_group_whole_ban",
                                {"group_id": int(group_id), "enable": bool(enable)})

    async def set_group_name(self, group_id: int, name: str) -> dict:
        return await self._post("/set_group_name",
                                {"group_id": int(group_id), "name": str(name)[:30]})

    async def set_group_card(self, group_id: int, user_id: int, card: str) -> dict:
        return await self._post("/set_group_card", {"group_id": int(group_id),
                                                    "user_id": int(user_id),
                                                    "card": str(card)[:20]})

    async def set_group_special_title(self, group_id: int, user_id: int, title: str) -> dict:
        return await self._post("/set_group_special_title", {"group_id": int(group_id),
                                                             "user_id": int(user_id),
                                                             "title": str(title)[:12]})

    async def send_group_notice(self, group_id: int, content: str, image: str = "") -> dict:
        body = {"group_id": int(group_id), "content": str(content)[:2000]}
        if image:
            body["image"] = str(image)[:300]
        return await self._post("/send_group_notice", body)

    async def get_group_notice(self, group_id: int) -> dict:
        return await self._post("/get_group_notice", {"group_id": int(group_id)})

    async def get_group_root_files(self, group_id: int) -> dict:
        return await self._post("/get_group_root_files", {"group_id": int(group_id)})

    async def get_group_files_by_folder(self, group_id: int, folder_id: str) -> dict:
        return await self._post("/get_group_files_by_folder",
                                {"group_id": int(group_id), "folder_id": str(folder_id)})

    async def get_group_file_url(self, group_id: int, file_id: str, busid: int) -> dict:
        return await self._post("/get_group_file_url", {"group_id": int(group_id),
                                                        "file_id": str(file_id),
                                                        "busid": int(busid)})

    async def set_essence_msg(self, message_id: int) -> dict:
        return await self._post("/set_essence_msg", {"message_id": int(message_id)})

    async def delete_essence_msg(self, message_id: int) -> dict:
        return await self._post("/delete_essence_msg", {"message_id": int(message_id)})

    async def set_friend_profile_like(self, user_id: int) -> dict:
        return await self._post("/set_friend_profile_like", {"user_id": int(user_id)})

    async def get_friend_list(self) -> dict:
        return await self._post("/get_friend_list", {})

    async def get_login_info(self) -> dict:
        return await self._post("/get_login_info", {})

    async def get_online_clients(self) -> dict:
        return await self._post("/get_online_clients", {})

    async def set_qq_profile(self, nickname: str = "", signature: str = "") -> dict:
        body = {}
        if nickname:
            body["nickname"] = str(nickname)[:20]
        if signature:
            body["signature"] = str(signature)[:20]
        return await self._post("/set_self_profile", body)

    async def get_group_config(self, group_id: int) -> dict:
        """群配置读取（Lagrange/Lagrange.OneBot 独有扩展；NapCat 通常无此端点）。"""
        return await self._post("/get_group_config", {"group_id": int(group_id)})

    async def set_group_config(self, group_id: int, **kwargs) -> dict:
        """群配置修改（Lagrange 独有；可用键以网关为准：welcome_text/approval 等）。"""
        return await self._post("/set_group_config",
                                {"group_id": int(group_id), **{k: v for k, v in kwargs.items()
                                                               if k != "group_id"}})

    async def get_group_res(self, group_id: int, res_type: str) -> dict:
        """群资源（头像直链等；Lagrange 独有）。res_type: small_head/great_head。"""
        return await self._post("/get_group_res", {"group_id": int(group_id), "group_res": res_type})

    # ---------- v2.10 群管理员扩展（NapCat / Lagrange 均支持） ----------
    async def get_group_shut_list(self, group_id: int) -> dict:
        """当前被禁言成员列表（OneBot get_group_shut_list）。"""
        return await self._post("/get_group_shut_list", {"group_id": int(group_id)})

    async def set_group_leave(self, group_id: int, is_dismiss: bool = False) -> dict:
        """退出群聊（群主且 is_dismiss=True 时解散群）。"""
        return await self._post("/set_group_leave",
                                {"group_id": int(group_id), "is_dismiss": bool(is_dismiss)})

    # ---------- v2.10 QQ空间（NapCat 扩展动作） ----------
    async def send_qzone_msg(self, content: str, images: list, ugc_right: int = 1,
                             target_uins: list = None) -> dict:
        """发表 QQ空间说说（NapCat send_qzone_msg）。images 支持 file:// / http(s):// / base64://。"""
        body: dict = {"content": str(content), "images": list(images or []),
                      "ugc_right": int(ugc_right)}
        if target_uins:
            body["target_uins"] = [int(x) for x in target_uins]
        return await self._post("/send_qzone_msg", body, timeout=60.0)

    async def delete_qzone_msg(self, tid: str) -> dict:
        """删除 QQ空间说说（NapCat delete_qzone_msg）。"""
        return await self._post("/delete_qzone_msg", {"tid": str(tid)})

    async def send_private_message(self, user_id: int, message: str) -> bool:
        if not message:
            return False
        payload = {"user_id": user_id, "message": message}
        # 统一入口（任务书 §13）：Milky 模式映射为 send_private_message 并带 Bearer
        res = await self._post("send_private_msg", payload, timeout=10.0)
        if not res.get("ok"):
            _M_SEND_FAIL.inc({"target": "private"})
            return False
        return True
        # 统一入口（任务书 §13）：Milky 模式映射为 send_private_message 并带 Bearer
        res = await self._post("send_private_msg", payload, timeout=10.0)
        if not res.get("ok"):
            _M_SEND_FAIL.inc({"target": "private"})
            return False
        return True
