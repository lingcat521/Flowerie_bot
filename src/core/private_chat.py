"""私聊会话（v2.14.0）：按 QQ 号隔离的上下文 / 记忆 / 人格 / AI 对话。

隔离设计：私聊用「虚拟群号」 -user_id 作为上下文、记忆、人格、预算、冷却的 key。
QQ 群号恒为正数，负 key 不会与真实群冲突；用户之间、用户与群之间天然隔离。
消息出站走 sender.send_private_message，入库与预算记账仍用虚拟 key（不串号）。
"""
import time

from src.core.conversation import allow_memory
from src.core.memory_hook import apply_memory_update
from src.services.multimodal import native_event_images
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


def private_key(user_id: int) -> int:
    """私聊的虚拟会话 key（负数，永不与真实群号冲突）。"""
    return -int(user_id)


def allowed_qqs(config) -> set:
    """允许私聊的 QQ 集合：PRIVATE_CHAT_ALLOWED_QQS ∪ ADMIN_QQ_IDS（管理员总能私聊）。"""
    ids = set()
    for raw in list(getattr(config, "PRIVATE_CHAT_ALLOWED_QQS", None) or []) + \
            list(getattr(config, "ADMIN_QQ_IDS", None) or []):
        try:
            ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    return ids


def is_allowed(config, user_id: int) -> bool:
    return int(user_id) in allowed_qqs(config)


def private_poke_allowed(config, user_id, event=None) -> bool:
    """私聊戳戳授权：复用私聊开关/陌生人限制/白名单，防止陌生人戳戳触发发送。"""
    if not getattr(config, "PRIVATE_CHAT_ENABLED", False):
        return False
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return False
    if uid <= 0:
        return False
    scene = str(getattr(event, "scene", "") or "friend")
    if scene in ("temp", "stranger") and not getattr(config, "PRIVATE_CHAT_ALLOW_STRANGERS", False):
        return False
    return is_allowed(config, uid)


def _cooldown_ok(host, user_id: int, seconds: int, *, consume: bool = True) -> bool:
    """每人独立冷却（放在 host 上，避免模块级全局状态影响多实例测试）。

    consume=False 仅做预检不更新时间戳，供 assemble/vision 之前短路，避免冷却内
    消息仍触发昂贵识图与解析，同时不占用指令/空消息的冷却配额。
    """
    store = getattr(host, "_private_last_ts", None)
    if store is None:
        if not consume:
            return True
        store = {}
        setattr(host, "_private_last_ts", store)
    now = time.monotonic()
    if seconds > 0 and now - float(store.get(user_id, 0.0)) < seconds:
        return False
    if not consume:
        return True
    store[user_id] = now
    if len(store) > 2000:
        # 有界清理：只淘汰过期/最旧条目，绝不整表 clear（否则可批量撑满绕过限速）
        cutoff = now - max(60.0, float(seconds or 0))
        for key in [k for k, v in list(store.items()) if now - float(v) >= cutoff]:
            store.pop(key, None)
        while len(store) > 2000:
            oldest = min(store, key=store.get)
            store.pop(oldest, None)
    return True


async def handle_private_event(host, event) -> None:
    """私聊消息入口（由 MessageRouter.process_event 分派）。"""
    config = host.config
    if not getattr(config, "PRIVATE_CHAT_ENABLED", False):
        return
    if event.kind != "message":
        return
    user_id = int(event.actor_id or 0)
    if user_id <= 0:
        return
    scene = str(getattr(event, "scene", "") or "friend")
    if scene in ("temp", "stranger") and not getattr(config, "PRIVATE_CHAT_ALLOW_STRANGERS", False):
        logger.info("private_rejected user=%s reason=scene:%s", user_id, scene,
                    extra={"event": "private_rejected"})
        return
    if not is_allowed(config, user_id):
        logger.info("private_rejected user=%s reason=not_allowed", user_id,
                    extra={"event": "private_rejected"})
        return
    key = private_key(user_id)
    state = host.policy_engine.get_group_state(key)
    msg_id = event.message_id
    if msg_id is not None:
        if msg_id in state.processed_msg_ids:
            return
        state.processed_msg_ids.append(msg_id)
    workflow = getattr(host, "workflows", None)
    if workflow and await workflow.legacy(event, key):
        return
    raw_time = event.timestamp or int(time.time())
    text = str(event.text or "").strip()
    is_command = text.startswith("/")
    cooldown_seconds = int(getattr(config, "PRIVATE_CHAT_COOLDOWN_SECONDS", 3) or 0)
    # 冷却预检提前到 assemble（含图片识图/转发/卡片解析）之前：冷却期内直接短路；
    # 指令不预检也不消费冷却，空消息在 assemble 后才判定、不占用配额。
    if not is_command and not _cooldown_ok(host, user_id, cooldown_seconds, consume=False):
        logger.debug("private_cooldown user=%s", user_id)
        return
    full_text, image_descriptions, *_ = await host.assembler.assemble(event, user_id, key, raw_time)
    if full_text:
        host.policy_engine.add_context(key, user_id, full_text[:200], is_bot=False, digest_text=full_text)
    if is_command and await host.commands.handle(text, user_id, key, private_user_id=user_id):
        return
    images = native_event_images(config, event)
    if not text and not (image_descriptions or images):
        return
    # 指令/空消息/隐私判定之后才消费冷却配额（否则 /help 也会被冷却拦下）
    if not _cooldown_ok(host, user_id, cooldown_seconds):
        logger.debug("private_cooldown user=%s", user_id)
        return
    if not await host.ai_gateway.precheck_allowed(key, user_id):
        logger.info("private_budget_rejected user=%s", user_id, extra={"event": "budget_rejected"})
        return
    context_text = host.policy_engine.get_context_text(
        key, max_messages=max(1, int(getattr(config, "PRIVATE_CHAT_CONTEXT_SIZE", 40) or 40)))
    user_prompt = full_text.strip()
    if not user_prompt and image_descriptions:
        user_prompt = "用户刚刚发了一张图片，图片内容：%s" % "; ".join(image_descriptions)
    if not user_prompt:
        return
    reply, memory_update, denied = await host.guarded_chat(
        key, user_id, user_message=user_prompt, context=context_text, is_mentioned=False,
        **({"_trusted_contact": scene not in ("temp", "stranger")} if workflow else {}),
        **({"images": tuple(images)} if images else {}))
    if denied:
        logger.info("private_budget_rejected user=%s", user_id, extra={"event": "budget_rejected"})
        return
    await apply_memory_update(
        host.memory_manager, host.policy_engine, memory_update, user_id, key, str(msg_id or ""),
        not allow_memory(config, key))
    if not reply:
        return
    ok = await host._send_reply(reply, user_id=user_id, record_key=key)
    logger.info("private_reply_sent user=%s ok=%s len=%d", user_id, ok, len(str(reply)),
                extra={"event": "private_reply_sent"})
