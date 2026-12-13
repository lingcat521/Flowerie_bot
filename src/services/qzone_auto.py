"""AI 自主发 QQ空间动态（v2.12.0）：后台定时任务的服务层实现。

为什么独立成模块：MessageRouter 有 650 行硬门禁（tests/test_web_ui_persona_knowledge.py），
自主发动态属于"服务能力"而不是"消息编排"，放这里既能复用测试，也不撑爆路由器。

行为约束：
- AI_QZONE_ENABLED 必须开（registry.qzone_enabled()）；
- 每日条数由 AiToolRegistry（AI_QZONE_MAX_PER_DAY）兜底；
- 模型必须输出 JSON（content + images），否则不发——绝不让模型随手写段话就贴出去；
- 任何异常只记日志，不打断主循环。
"""
import asyncio
import json
import os
import time
from typing import Any, Callable, Dict, Optional

from src.business.editorial import TOPICS
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里抓第一个 JSON 对象（容忍前后废话与代码块包裹）。"""
    decoder = json.JSONDecoder()
    for i, char in enumerate(text[:6000]):
        if char == "{":
            try:
                obj, _ = decoder.raw_decode(text, i)
            except (ValueError, RecursionError):
                continue
            if isinstance(obj, dict):
                return obj
    return None


class QzoneAutoPoster:
    """定时让模型自己写一条说说 + 挑图并发布。"""

    def __init__(self, config, registry_provider: Callable[[], Any],
                 chat: Callable[..., Any], context_provider=None, persona_provider=None):
        self.config = config
        self.last_run = None
        self._registry = registry_provider
        self._chat = chat
        self.editorial = None
        self.review = os.getenv("FLOWERIE_QZONE_REVIEW", "").lower() in {"1", "on", "true"}
        self._persona = persona_provider

    def _hours(self) -> int:
        try:
            return max(1, int(getattr(self.config, "AI_QZONE_AUTO_INTERVAL_HOURS", 24) or 24))
        except (TypeError, ValueError):
            return 24

    async def loop(self) -> None:
        hours = self._hours()
        # 启动后先歇一会再发第一条（别抢启动阶段）
        await asyncio.sleep(min(300, hours * 3600))
        while True:
            try:
                result = await self.once()
                self.last_run = {"at": time.time(), "status": (
                    "skipped" if result is None else "done" if result.get("ok") else "failed")}
            except Exception as e:  # noqa: BLE001 —— 自主任务失败不能打崩主循环
                self.last_run = {"at": time.time(), "status": "failed"}
                logger.warning("qzone_auto_failed err=%s: %s", type(e).__name__, e)
            await asyncio.sleep(max(60, hours * 3600))

    async def once(self) -> Optional[Dict[str, Any]]:
        registry = self._registry() if callable(self._registry) else self._registry
        if registry is None or not registry.qzone_enabled():
            return None
        if not getattr(self.config, "AI_QZONE_AUTO_ENABLED", True):
            return None
        images = (await registry.describe_pool())[:8]
        available = {it["id"] for it in images}
        topic = TOPICS[int(time.time() // (3600 * self._hours())) % len(TOPICS)]
        prompt = (
            "请为花璃写一条自然的公开动态，30 到 120 字。选题为" + topic +
            "。图片可选 0 到 2 张。只输出 JSON，格式为 "
            '{"content": "正文", "images": ["图片名"]}。可用图库如下\n' +
            json.dumps([{k: str(it[k])[:240] for k in ("id", "desc")} for it in images], ensure_ascii=False))
        reply, _mem, denied = await self._chat(0, 0, user_message=prompt, context="", is_mentioned=False)
        if denied or not isinstance(reply, str):
            return None
        data = extract_json_object(reply)
        if not data or not isinstance(data.get("content"), str):
            return None
        content, names = data["content"].strip(), data.get("images", [])
        if not content or len(content) > 2000 or not isinstance(names, list) or len(names) > 2:
            return None
        if not all(isinstance(name, str) and name in available for name in names):
            return None

        if self.editorial:
            draft = await self.editorial.propose(content, names, topic)
            if draft is None:
                return None
            if self.review:
                return {"ok": True, "status": "draft", "uid": draft.uid}
            return await self.editorial.publish(draft, self.publish_payload)
        if self.review:
            return None
        return await self.publish_payload({"content": content, "images": names})

    async def publish_payload(self, payload):
        registry = self._registry()
        if not registry or not registry.qzone_enabled() or not getattr(self.config, "AI_QZONE_AUTO_ENABLED", True):
            return None
        if payload.get("images"):
            available = {entry["id"] for entry in await registry.describe_pool()}
            if any(name not in available for name in payload["images"]):
                return None
        result = await registry.call_tool("qzone_post", payload)
        try:
            return json.loads(result) if isinstance(result, str) else None
        except ValueError:
            return None


def attach_auto_poster(router) -> "QzoneAutoPoster":
    """在路由器上挂自主发动态任务（组合根式注入，路由器只留一行调用）。"""
    async def compose(group_id, user_id, **kwargs):
        return await router.guarded_chat(group_id, user_id, purpose="editorial", **kwargs)

    poster = QzoneAutoPoster(
        router.config, lambda: getattr(router, "ai_tools", None), compose,
        context_provider=router.policy_engine, persona_provider=router.persona_manager)
    if getattr(router, "workflows", None):
        poster.editorial = router.workflows.editorial
    router._qzone_poster = poster
    router.task_manager.register("qzone_auto", poster.loop())
    return poster
