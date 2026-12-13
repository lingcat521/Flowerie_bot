"""Publishing requires a claim on an immutable revision. No chat history is used as source."""

import asyncio
import re
import time
import unicodedata

from .store import Room, fingerprint

TOPICS = (
    "用一个轻松的问题邀请读者聊喜欢的音乐",
    "分享一个季节或颜色带来的联想",
    "聊聊一款游戏的玩法偏好",
    "围绕图片或日常小物写一句随想",
)


class Editorial:
    def __init__(self, store, room: Room, clock=time.time):
        self.store, self.room, self.clock = store, room, clock

    async def propose(self, content, images, topic):
        now = int(self.clock())
        text = unicodedata.normalize("NFKC", content).casefold()
        key = re.sub(r"[\W_]+", "", text)
        if not key or not 1 <= len(content) <= 2000:
            return None
        item, created = await asyncio.to_thread(
            self.store.create,
            self.room,
            "post",
            "editor",
            "draft",
            {"content": content, "images": images, "topic": topic},
            now,
            source=fingerprint(key),
            cap=20,
            ttl=7 * 86400,
        )
        return item if created else None

    async def cancel(self, item):
        if item.room != self.room or item.kind != "post" or item.state != "draft":
            return None
        return await asyncio.to_thread(self.store.change, item, "cancelled", "editor", "cancel", int(self.clock()))

    async def publish(self, item, publish):
        if item.room != self.room or item.kind != "post" or item.state != "draft":
            return None
        # Re-read persisted content so a mutated draft object cannot replace approved text.
        current = await asyncio.to_thread(self.store.get, self.room, item.uid, int(self.clock()))
        if item != current:
            return None
        claimed = await asyncio.to_thread(self.store.change, current, "unknown", "editor", "claim", int(self.clock()))
        if not claimed:
            return None
        result = await publish({k: claimed.data[k] for k in ("content", "images")})
        if isinstance(result, dict) and result.get("ok") and result.get("tid"):
            await asyncio.to_thread(
                self.store.change,
                claimed,
                "published",
                "editor",
                "receipt",
                int(self.clock()),
                data=dict(claimed.data, tid=str(result["tid"])),
            )
        return result

    async def moderate(self, text, publish):
        parts = text.split()
        now = int(self.clock())
        if len(parts) == 1:
            drafts = await asyncio.to_thread(self.store.items, self.room, "post", now, state="draft")
            return "\n".join(x.uid + " " + x.data["content"][:30] for x in drafts) or "暂无草稿。"
        if len(parts) != 3:
            return "用法 /草稿 查看|发布|取消 编号"
        _, action, uid = parts
        draft = await asyncio.to_thread(self.store.get, self.room, uid, now)
        if not draft or draft.kind != "post" or draft.state != "draft":
            return "草稿不可用。"
        if action == "查看":
            return draft.data["content"] + "\n图片 " + (", ".join(draft.data["images"]) or "无")
        if action == "取消":
            return "已取消。" if await self.cancel(draft) else "状态已变化。"
        if action == "发布":
            if len(draft.data["content"]) > 1000:
                return "草稿过长，无法在聊天中完整确认。"
            result = await self.publish(draft, publish)
            if result and result.get("ok") and result.get("tid"):
                return "已发布。"
            return "未确认发布成功，请在平台核对。"
        return "未知操作。"
