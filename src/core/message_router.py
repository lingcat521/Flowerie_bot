import asyncio
import random
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:  # pragma: no cover - 仅类型注解
    from src.plugins.manager import PluginManager

from src.adapters import InternalEvent, OneBotEventParser  # 消息边界（Phase 5）
from src.business.insight_recorder import note_decision, note_inbound
from src.business.shared_commands import protected_command
from src.business.threads import focus, mark_answer, mark_turn
from src.config import Settings
from src.core import name_mention as _name_mention
from src.core.ai_gateway import AiGateway
from src.core.budget_manager import BudgetManager
from src.core.command_handler import CommandHandler
from src.core.conversation import active_candidates, allow_memory
from src.core.memory_hook import apply_memory_update, record_self_claim
from src.core.message_assembler import MessageAssembler
from src.core.policy_engine import PolicyEngine
from src.core.private_chat import handle_private_event, private_poke_allowed
from src.core.private_chat import private_key as _private_key
from src.core.reply_dispatch import ReplyDispatchMixin
from src.core.reply_guard import cooldown_reason, is_image_only_message, is_summoned
from src.core.reply_plan import first_text
from src.core.sanitizer import sanitize_untrusted_text
from src.models import GroupMessage
from src.services.ai_client import AIClient
from src.services.file_parser import FileParser, group_file_parse_enabled
from src.services.mcp_tool_manager import McpToolManager
from src.services.meme_knowledge_manager import MemeKnowledgeManager
from src.services.meme_summary import MemeSummaryService
from src.services.memory_manager import MemoryManager
from src.services.message_analyzer import MessageAnalyzer
from src.services.multimodal import native_event_images
from src.services.persona_manager import PersonaManager
from src.services.prompt_manager import PromptManager
from src.services.sender import Sender
from src.services.sticker_manager import StickerManager
from src.utils.circuit_breaker import CircuitBreaker
from src.utils.logging_setup import get_logger
from src.utils.metrics import registry
from src.utils.task_manager import BackgroundTaskManager

logger = get_logger(__name__)

# Metrics（进程内 registry 单例，不引入外部监控设施）
_M_RECEIVED = registry.counter("received_messages_total", "收到的群消息总数")
_M_PROCESSED = registry.counter("processed_messages_total", "通过去重、进入处理流程的消息总数")
_M_REJECTED = registry.counter("rejected_messages_total", "被拒绝的消息总数（按原因）", ["reason"])

class MessageRouter(ReplyDispatchMixin):
    """事件分发与消息处理（流程编排）。

    上帝类拆分后只负责：
    - 事件分发（消息/上传/戳戳）与消息处理主流程
    - 回复决策、AI 调用编排、记忆记录
    - 后台循环（主动聊天 / 上下文备份）
    指令处理 → CommandHandler；AI 预算 → BudgetManager；消息组装 → MessageAssembler。
    """

    def __init__(
        self,
        config: Settings,
        ai_client: AIClient,
        memory_manager: MemoryManager,
        file_parser: FileParser,
        sender: Sender,
        policy_engine: PolicyEngine,
        task_manager: Optional[BackgroundTaskManager] = None,
        prompt_manager: Optional["PromptManager"] = None,
        sticker_manager: Optional["StickerManager"] = None,
        tool_manager: Optional["McpToolManager"] = None,
        persona_manager: Optional["PersonaManager"] = None,
        meme_manager: Optional["MemeKnowledgeManager"] = None,
        meme_summary: Optional["MemeSummaryService"] = None,
        budget: Optional["BudgetManager"] = None,
        plugin_manager: Optional["PluginManager"] = None,
        event_parser: Optional[Any] = None,
        blossom_memory: Optional[Any] = None,
        resource_fetcher: Optional[Any] = None,
    ):
        self.config = config
        self.insight = None
        self.ai_client = ai_client
        self.message_analyzer = MessageAnalyzer(config, lambda: self.ai_client.client)
        self.memory_manager = memory_manager
        self.sender = sender
        # 消息边界（Phase 5）：OneBot raw → InternalEvent；None 时按默认构造（行为不变）
        self._event_parser = event_parser or OneBotEventParser(bot_qq=getattr(config, "BOT_QQ", None))
        self.policy_engine = policy_engine
        self.global_state = self.policy_engine.global_state
        # 插件系统（Plugin System v1）：None 时不投递事件（不影响现有行为）
        self.plugin_manager = plugin_manager
        # 自定义 Prompt（全局/群聊）：None 时跳过（不影响现有行为）
        self.prompt_manager = prompt_manager
        # 表情包（Sticker）：None 时跳过（不影响现有行为）
        self.sticker_manager = sticker_manager
        # MCP 工具：None 或未启用时走纯聊天路径（不影响现有行为）
        self.tool_manager = tool_manager
        # 人格系统：None 时回退内置默认人格（不影响现有行为）
        self.persona_manager = persona_manager
        # 群聊梗知识：None 时不记录/不注入（不影响现有行为）
        self.meme_manager = meme_manager
        # 每日梗总结任务：None 或未启用时不注册
        self.meme_summary = meme_summary
        # 消息组装（文本/识图/转发/卡片/文件/存档）→ MessageAssembler
        # 资源取数出口（Gate R）：协议无关，由组合根注入（Adapter 层实现）
        self.assembler = MessageAssembler(config, ai_client, file_parser, self.global_state,
                                          resource_fetcher=resource_fetcher)
        # 指令处理 → CommandHandler
        self.commands = CommandHandler(config, sender, memory_manager, prompt_manager, meme_manager=meme_manager)
        # AI 预算/限速 → BudgetManager（外部可注入共享实例，供每日总结等复用同一计数）
        self.budget = budget or BudgetManager(config, self.global_state, sender)
        # 后台任务统一管理（TaskManager：注册/跟踪/异常记录/优雅关闭）
        self.task_manager = task_manager or BackgroundTaskManager()
        # AI 准入层（熔断/预算/人格/知识/重试）→ AiGateway（防上帝类）。
        # 可变依赖以 provider 传入：gateway 动态读取 router 当前属性（测试可热替换）
        self.ai_gateway = AiGateway(
            config, lambda: self.ai_client, lambda: self.budget,
            prompt_manager=lambda: self.prompt_manager,
            tool_manager=lambda: self.tool_manager,
            persona_manager=lambda: self.persona_manager,
            meme_manager=lambda: self.meme_manager,
            blossom_memory=lambda: getattr(self, "blossom_memory", None),
            nicknames=lambda: getattr(self, "group_nicknames", None),
            style_rules=lambda: getattr(self, "group_style_rules", None),
            profile_manager=lambda: getattr(self, "profile_service", None),
            ai_tools=lambda: getattr(self, "ai_tools", None),
        )
        # 群特色昵称：由 main 创建并注入（与 Web UI 共享同一实例；gateway provider 动态读）
        # 花语记忆（可写 provider：测试可热替换）
        self.blossom_memory = blossom_memory
        # 兼容属性：熔断器/群级熔断容器由 AiGateway 持有（旧调用路径）
        self.provider_breaker = self.ai_gateway.provider_breaker
        self.group_breakers = self.ai_gateway.group_breakers
        # 并发上限（WS 层限制 AI/识图并发）；惰性创建：Py3.9 Semaphore 构造即绑事件循环
        self._process_semaphore: Optional[asyncio.Semaphore] = None

    @property
    def process_semaphore(self) -> asyncio.Semaphore:
        if self._process_semaphore is None:
            self._process_semaphore = asyncio.Semaphore(max(1, self.config.MAX_CONCURRENT_AI))
        return self._process_semaphore

    async def start(self):
        """启动主动聊天循环（若配置允许）与上下文备份循环（经 TaskManager 注册）"""
        if not self.config.ONLY_REPLY_WHEN_AT and getattr(self.config, "PROACTIVE_CHAT_ENABLED", True):
            self.task_manager.register("active_chat", self._active_chat_loop())
        if getattr(self.config, "AI_QZONE_AUTO_ENABLED", False):   # 自主发动态（service 层）
            from src.services.qzone_auto import attach_auto_poster
            attach_auto_poster(self)
            logger.info("Active chat loop started")
        # 周期备份上下文（意外去世后重启可恢复最近 50 条）
        self.task_manager.register("context_backup", self._context_backup_loop())
        logger.info("Context backup loop started (every %ss)", self.config.CONTEXT_BACKUP_INTERVAL)
        # 表情包 Vision 索引（一次性后台任务；失败不影响启动，单文件失败跳过）
        if self.sticker_manager and self.sticker_manager.is_enabled():
            self.task_manager.register("sticker_index", self.sticker_manager.scan_and_index())
        # MCP 工具列表同步（失败不阻塞启动；工具列表为空则不会注入 tools）
        if self.tool_manager is not None and self.tool_manager.is_enabled():
            self.task_manager.register("mcp_tools_sync", self.tool_manager.sync_tools())
        # 每日梗总结（MEME_LEARNING_ENABLED=true 时注册；批量、有界、可降级）
        if self.meme_summary is not None and self._meme_learning_enabled():
            self.task_manager.register("meme_summary", self.meme_summary.run_loop())
            logger.info("Meme summary loop started (every %sh)",
                        getattr(self.config, "MEME_SUMMARY_INTERVAL_HOURS", 24))

    def _meme_learning_enabled(self) -> bool:
        return bool(getattr(self.config, "MEME_LEARNING_ENABLED", False))

    async def stop(self):
        # 先等待已排队的溢出分段发送完（有界等待），再统一取消后台任务
        await self._drain_overflow(timeout=15.0)
        # 统一取消并等待所有后台任务（TaskManager 负责异常记录与超时强杀）
        await self.task_manager.shutdown(timeout=5.0)
        # 停前最后保存一次上下文
        await self.policy_engine.save_context_backup()

    async def _context_backup_loop(self):
        """周期性保存每群最近 50 条上下文 + 清理陈旧用户状态。"""
        interval = max(10, self.config.CONTEXT_BACKUP_INTERVAL)
        while True:
            try:
                await asyncio.sleep(interval)
                await self.policy_engine.save_context_backup()
                # 内存治理：清理过期 TTL 状态 + 超过 24h 无活动的群状态
                self.policy_engine.prune_stale_state()
                self.policy_engine.prune_stale_groups()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Context backup loop error: %s", e)

    async def process_event(self, data: Dict[str, Any]) -> None:
        # ---- Phase 5：单点解析（OneBot raw → InternalEvent）；parse 不抛（未知→kind=unknown）----
        event = self._event_parser.parse(data)
        # 插件事件投递（受控运行时；领域 kind；插件异常被隔离，不阻塞主消息流程）
        if self.plugin_manager is not None and not protected_command(event):
            try:
                await self.plugin_manager.dispatch_event(event.kind, self._plugin_payload(event))
            except Exception as e:  # noqa: BLE001 - 插件系统异常绝不影响主流程
                logger.error("plugin_dispatch_error reason=%s", e, extra={"event": "plugin_error"})
        # ---- 业务分支（unknown/request 等旧行为 = 不进入业务，保持等价）----
        if event.kind == "message":
            if event.scope == "group":
                await self._handle_message(event)
            else:
                await handle_private_event(self, event)   # 私聊：按 QQ 号隔离（v2.14.0）
        elif event.kind == "notice":
            if event.notice_kind == "group_upload":
                self._handle_group_upload(event)
            elif event.notice_kind == "poke":
                await self._handle_poke(event)

    @staticmethod
    def _plugin_payload(event: InternalEvent) -> Dict[str, Any]:
        """投递给插件的事件负载（领域语义；源由 parser 在边界产出，无二次转换）。"""
        try:
            from src.utils.trace import get_trace_id
            trace_id = get_trace_id()
        except Exception:  # noqa: BLE001
            trace_id = ""
        payload: Dict[str, Any] = {
            "kind": event.kind,
            "scope": event.scope,
            "group_id": event.group_id,
            "user_id": event.actor_id,
            "message_id": event.message_id,
            "time": event.timestamp,
            "text": event.text[:2000],
            "at_list": [str(a) for a in event.mentions[:20]],
            "images": event.images[:10],
            "reply_id": event.reply_id,
            "operator_id": event.operator_id or event.actor_id,
            "trace_id": trace_id,
        }
        # kind 专属字段（与边界转换前的输出完全一致）
        if event.kind == "notice":
            payload["notice_kind"] = event.notice_kind
        elif event.kind == "request":
            payload["request_kind"] = event.request_kind
        elif event.kind == "lifecycle":
            payload["lifecycle_kind"] = event.lifecycle_kind
        return payload

    # ---------- 消息处理 ----------
    def _in_whitelist(self, group_id: int) -> bool:
        """群白名单：空=放行所有群；设置后只有白名单群能触发任何行为（消息/戳戳/文件）。"""
        return not self.config.ALLOWED_GROUP_IDS or group_id in self.config.ALLOWED_GROUP_IDS

    async def _handle_message(self, event: InternalEvent) -> None:
        if event.scope != "group":
            return
        group_id = event.group_id
        if not group_id:
            return

        logger.info(
            "message_received group=%s user=%s msg_id=%s",
            group_id, event.actor_id, event.message_id,
            extra={"event": "message_received", "group_id": group_id},
        )
        _M_RECEIVED.inc()

        if not self._in_whitelist(group_id):
            logger.debug("Group %s not in whitelist, ignoring", group_id)
            _M_REJECTED.inc({"reason": "whitelist"})
            logger.info("message_rejected group=%s reason=whitelist", group_id, extra={"event": "message_rejected"})
            return

        message_array = event.message_segments or []   # parser 已规范化（str→text 段；非法→[]）
        # OneBot11 兼容：纯文本消息可能以字符串形式下发（而非段数组）
        if isinstance(message_array, str):
            message_array = [{"type": "text", "data": {"text": message_array}}]
        elif not isinstance(message_array, list):
            logger.debug("Unsupported message format: %s", type(message_array).__name__)
            message_array = []

        raw_time = event.timestamp or int(time.time())
        user_id = event.actor_id
        msg_id = event.message_id
        if not user_id:
            _M_REJECTED.inc({"reason": "no_user"})
            return

        # 消息去重（在指令处理之前：NapCat 重投旧消息时，指令也不会重复执行）
        state = self.policy_engine.get_group_state(group_id)
        if msg_id is not None and msg_id in state.processed_msg_ids:
            logger.debug("Message %s already processed", msg_id)
            _M_REJECTED.inc({"reason": "duplicate"})
            return
        if msg_id is not None:
            state.processed_msg_ids.append(msg_id)
        _M_PROCESSED.inc()

        workflow = getattr(self, "workflows", None)
        if workflow and await workflow.legacy(event, group_id):
            return
        full_text, image_descriptions, is_reply_to_bot, has_reply_to_other, has_at_others = await self.assembler.assemble(
            event, user_id, group_id, raw_time,
        )
        clean_text, is_mentioned = event.text, event.is_mentioned
        images = native_event_images(self.config, event)

        # 用户命令（P2-9 记忆管理：/help /memory /forget /forget_me；管理员 /memory_clear /memory_dump）
        if clean_text.strip().startswith("/") and await self.commands.handle(clean_text.strip(), user_id, group_id):
            return

        use_analyzer = group_id in (getattr(self.config, "MESSAGE_ANALYSIS_GROUP_IDS", None) or ())
        detect_toxic = group_id in (self.config.TOXIC_GROUP_IDS or ())
        silent_memory = not is_summoned(is_mentioned, is_reply_to_bot)
        claim, toxic = None, False
        if use_analyzer:
            analysis = await self.message_analyzer.analyze(
                group_id, user_id, clean_text, detect_toxic=detect_toxic,
                detect_preference=silent_memory and not has_at_others and not self._memory_disabled(group_id)
                and getattr(self.config, "MEMORY_ENABLED", True),
            )
            claim, toxic = analysis.preference, analysis.toxic
        if not use_analyzer and detect_toxic:
            toxic = await self.ai_gateway.guarded_is_toxic(group_id, user_id, full_text)
        if toxic:
            if workflow:
                await workflow.flagged(event)
            now = time.time()
            if now - self.global_state.last_toxic_warning.get(group_id, 0) >= self.config.TOXIC_WARNING_COOLDOWN:
                await self.sender.send_group_message(group_id, "请先暂停一下，避免引战，尽量就事论事。")
                self.global_state.last_toxic_warning.set(group_id, now)
                self.policy_engine.record_bot_reply(group_id)
            return

        # 构建消息对象
        msg = GroupMessage(
            group_id=group_id,
            user_id=user_id,
            message_id=msg_id,
            raw_message=full_text,
            message_array=message_array,
            time=raw_time,
            clean_text=clean_text,
            is_mentioned=is_mentioned,
            is_reply_to_bot=is_reply_to_bot,
            has_reply_to_other=has_reply_to_other,
            has_at_others=has_at_others,
            full_text=full_text,
        )

        named = _name_mention.detect(msg, self.config, getattr(self, "group_nicknames", None))
        note_inbound(self.insight, self.config, msg, raw_time)
        directed = is_mentioned or is_reply_to_bot or has_reply_to_other or has_at_others or named
        # 更新上下文
        self.policy_engine.add_context(group_id, user_id, full_text[:200], is_bot=False, digest_text=full_text)

        turn = mark_turn(state.context, event, directed)

        # 梗知识消息缓冲（总结数据源；缓冲记录始终有界，避免开关切换瞬间丢数据）
        if self.meme_manager is not None and full_text and full_text.strip():
            self.meme_manager.record_message(group_id, user_id, full_text, raw_time)

        if (not use_analyzer and silent_memory and not self._memory_disabled(group_id)
                and self.policy_engine.should_force_memory(clean_text, full_text, has_at_others)):
            claim = clean_text[:100]
        if claim is not None:
            await record_self_claim(self.memory_manager, claim, user_id, group_id, msg_id)
            if self.config.ONLY_REPLY_WHEN_AT or not named:
                note_decision(self.insight, self.config, msg, False, reason="self_claim")
                return

        # 只跟读群里多人共同说的原文，避免把引用、文件摘要、识图描述或点名当成复读。
        if (not self.config.ONLY_REPLY_WHEN_AT and not directed and clean_text and full_text == clean_text and not images
                and getattr(self.config, "REPEAT_ENABLED", True)
                and self.policy_engine.check_and_record_repeat(clean_text, group_id, user_id)):
            sent_repeat = await self.sender.send_group_message(group_id, clean_text)
            if sent_repeat:
                self.policy_engine.record_bot_reply(group_id)
                self.policy_engine.add_context(group_id, 0, clean_text, is_bot=True)
            note_decision(self.insight, self.config, msg, bool(sent_repeat),
                          reason="repeat" if sent_repeat else "send_failed",
                          action="reply" if sent_repeat else "silent")
            return

        # ---------- 决定是否回复 ----------
        if not getattr(self.config, "VISION_REPLY_ON_IMAGE", False) and is_image_only_message(
                getattr(msg, "full_text", ""), clean_text):
            note_decision(self.insight, self.config, msg, False, reason="image_only")
            logger.info("image_only_skip group=%s", group_id, extra={"event": "image_only_skip"})
            return
        self._last_reply_reason = None
        should_reply = self._should_reply(msg, named=named)
        reply_reason = self._last_reply_reason or ("engaged" if should_reply else "policy_skipped")
        if workflow:
            workflow.trace(workflow.room(group_id), turn["relation"], "candidate" if should_reply else "listen")
        if not should_reply:
            try:
                msg.decision_reason = reply_reason
            except Exception:  # noqa: BLE001
                pass
            note_decision(self.insight, self.config, msg, should_reply)
            return

        blocked = cooldown_reason(self.config, self.policy_engine, msg)
        if blocked:
            note_decision(self.insight, self.config, msg, False, reason=blocked)
            if workflow:
                workflow.trace(workflow.room(group_id), "reply", blocked)
            if blocked == "bot_cooldown":
                logger.info("bot_cooldown_skip group=%s", group_id, extra={"event": "bot_cooldown_skip"})
            else:
                logger.debug(f"User {user_id} in cooldown, skip reply")
            return
        self.policy_engine.update_user_time(user_id, group_id)

        # ---------- 调用 AI（guarded_chat 仍是唯一准入/扣减点）----------
        # 不扣预算也不发提示，避免被拒的消息白构建上下文与表情包上下文（fix.txt ③）
        if not await self.ai_gateway.precheck_allowed(group_id, user_id):
            note_decision(self.insight, self.config, msg, False, reason="budget")
            if workflow:
                workflow.trace(workflow.room(group_id), "reply", "budget")
            logger.info("budget_rejected group=%s user=%s", group_id, user_id, extra={"event": "budget_rejected"})
            _M_REJECTED.inc({"reason": "budget"})
            return
        context_text = self.policy_engine.get_context_text(group_id, max_messages=150)
        context_text = focus(state.context, turn, context_text)
        user_prompt = full_text if full_text.strip() else (
            f"用户刚刚发了一张图片，图片内容：{'; '.join(image_descriptions)}" if image_descriptions else "用户刚刚@了你，但没有说话。"
        )
        if self.sticker_manager and self.sticker_manager.is_enabled():
            suggest = getattr(self.sticker_manager, "suggest_for_message", None)
            sticker_ctx = (suggest(group_id, clean_text, images) if callable(suggest)
                           else self.sticker_manager.build_sticker_context(image_paths=images))
            if sticker_ctx:
                # 候选描述不能当成用户的原话去触发梗、画像和语义记忆检索。
                sticker_ctx, _ = sanitize_untrusted_text(sticker_ctx)
                context_text += "\n\n" + sticker_ctx
        logger.info("policy_pass group=%s user=%s", group_id, user_id, extra={"event": "policy_pass"})
        reply, memory_update, denied = await self.guarded_chat(
            group_id,
            user_id,
            user_message=user_prompt,
            context=context_text,
            is_mentioned=is_mentioned or is_reply_to_bot,
            **({"images": tuple(images)} if images else {}),
        )
        if denied:
            note_decision(self.insight, self.config, msg, False, reason="budget")
            if workflow:
                workflow.trace(workflow.room(group_id), "reply", "budget")
            # 预算/限速拦截：静默跳过（不发送"喵？"兜底）
            logger.info("budget_rejected group=%s user=%s", group_id, user_id, extra={"event": "budget_rejected"})
            _M_REJECTED.inc({"reason": "budget"})
            return

        # 处理记忆更新（memory_hook：权限边界 / 隐私 / 闸门校验）
        await apply_memory_update(
            self.memory_manager, self.policy_engine, memory_update, user_id, group_id, msg_id,
            self._memory_disabled(group_id))

        # 兜底：仍空则给个兜底回复
        has_sticker = bool(getattr(reply, "stickers", None))
        if is_mentioned and not first_text(reply) and not has_sticker:  # 兜底：不被静默吞掉
            reply = "喵？"

        if reply or has_sticker:
            sent = await self._dispatch_group_reply(reply, group_id, summoned=is_mentioned or is_reply_to_bot,
                                                    request_text=clean_text)
            note_decision(self.insight, self.config, msg, bool(sent),
                          reason=reply_reason if sent else "send_failed",
                          action="reply" if sent else "silent")
            # 发送期间如果有新的发言，不把交错的对话误归到本轮。
            if workflow:
                workflow.trace(workflow.room(group_id), "reply", "sent" if sent else "unsent")
            if sent and first_text(reply):
                mark_answer(state.context, turn, has_sticker, user_id)
        else:
            note_decision(self.insight, self.config, msg, False, reason="empty_reply")

    # ---------- 统一 AI 准入层（委托 AiGateway；防上帝类） ----------
    def _get_group_breaker(self, group_id: int) -> CircuitBreaker:
        """群级熔断器（委托 AiGateway；兼容旧调用）。"""
        return self.ai_gateway._get_group_breaker(group_id)

    # ---------- 群级记忆隐私开关（P3-13） ----------
    def _memory_disabled(self, group_id: int) -> bool:
        return not allow_memory(self.config, group_id)

    # ---------- 文件上传 ----------
    def _handle_group_upload(self, event: InternalEvent):
        file_data = event.notice_file or {}
        if not file_data or not group_file_parse_enabled(self.config):
            return
        group_id = event.group_id
        if not self._in_whitelist(group_id):
            logger.debug(f"Upload from non-whitelisted group {group_id}, ignoring")
            return
        user_id = event.actor_id
        if user_id and group_id:
            pending_key = f"{user_id}_{group_id}"
            self.global_state.pending_files[pending_key] = {
                "file_name": file_data.get("name", "未命名文件"),
                # 统一资源引用（Gate R）：边界层已把各协议的资源 id 归一成 ResourceRef ——
                # Core 不再认识协议侧的 id 字段名（取数交给注入的 resource_fetcher）
                "resource": file_data.get("resource"),
                "file_size": file_data.get("size", 0),
                "busid": file_data.get("busid", 0),
                "user_id": user_id,
                "group_id": group_id,
                "time": event.timestamp or time.time()
            }
            logger.debug(f"File upload cached: {file_data.get('name')} from {user_id} in {group_id}")
            # 待配对文件缓存治理：超过 10 分钟没等到消息的条目丢弃 + 总数上限
            # （防"上传了但一直没发消息"导致 pending_files 无限增长）
            self._prune_pending_files()

    def _prune_pending_files(self) -> None:
        now = time.time()
        stale_keys = [
            k for k, v in self.global_state.pending_files.items()
            if now - float(v.get("time", 0) or 0) > 600
        ]
        for k in stale_keys:
            self.global_state.pending_files.pop(k, None)
        # 总数上限：超限丢最旧的（dict 保持插入序）
        if len(self.global_state.pending_files) > 100:
            for k in list(self.global_state.pending_files)[:50]:
                self.global_state.pending_files.pop(k, None)

    # ---------- 戳戳 ----------
    # 每用户戳戳冷却（秒）：防戳戳刷屏刷爆消息发送
    POKE_USER_COOLDOWN = 10

    async def _handle_poke(self, event: InternalEvent):
        # target 优先级与旧逻辑一致：target_id → target → user_id（边界已提取 target_id；无则兜底 actor）
        target_id = event.target_id if event.target_id is not None else event.actor_id
        if target_id != self.config.BOT_QQ:
            return
        if not self.config.POKE_REPLY_ENABLED:
            return
        group_id = event.group_id
        user_id = event.actor_id
        if group_id:
            if not self._in_whitelist(group_id):
                logger.debug(f"Poke from non-whitelisted group {group_id}, ignoring")
                return
        elif not private_poke_allowed(self.config, user_id, event):
            return
        now = time.time()
        if user_id:
            if now - self.global_state.poke_last_time.get(user_id, 0.0) < self.POKE_USER_COOLDOWN:
                return
            self.global_state.poke_last_time.set(user_id, now)
        reply = self.policy_engine.get_poke_reply()
        if len(reply) > self.config.MAX_REPLY_LENGTH:
            reply = reply[:self.config.MAX_REPLY_LENGTH] + "..."
        if group_id:
            await self._send_reply(reply, group_id=group_id)
        else:
            await self._send_reply(reply, user_id=int(user_id), record_key=_private_key(int(user_id)))
        logger.info(f"Poke reply to {user_id} in {group_id}: {reply}")

    # ---------- 主动聊天循环（✅ 修复：区分留空和未配置） ----------
    async def _active_chat_loop(self):
        logger.info("Active chat loop started")
        while True:
            # 轮询间隔（配置化，默认值与旧硬编码一致）
            interval_min = max(1, int(getattr(self.config, "ACTIVE_CHAT_INTERVAL_MIN_SECONDS", 5) or 5))
            interval_max = max(interval_min, int(getattr(self.config, "ACTIVE_CHAT_INTERVAL_MAX_SECONDS", 10) or 10))
            await asyncio.sleep(random.randint(interval_min, interval_max))
            if not self.global_state.ws_connected:
                continue

            if self.config.ONLY_REPLY_WHEN_AT or not getattr(self.config, "PROACTIVE_CHAT_ENABLED", True):
                continue
            candidates, weights = active_candidates(
                self.policy_engine.groups, self.config.ALLOWED_GROUP_IDS, time.time())
            if not candidates:
                continue
            target_group = random.choices(candidates, weights=weights, k=1)[0]
            latest = self.policy_engine.groups[target_group].context[-1]
            if not self.policy_engine.should_active_chat(target_group):
                continue
            await self._do_active_chat(target_group, latest)

    async def _do_active_chat(self, group_id: int, latest=None):
        # 主动聊天也吃并发额度，防止与突发群消息叠加打爆 API
        async with self.process_semaphore:
            await self._do_active_chat_inner(group_id, latest)

    def _active_turn_current(self, group_id, latest):
        state = self.policy_engine.groups.get(group_id)
        return (group_id > 0 and self._in_whitelist(group_id) and self.global_state.ws_connected
                and not self.config.ONLY_REPLY_WHEN_AT and getattr(self.config, "PROACTIVE_CHAT_ENABLED", True)
                and self.policy_engine.active_chat.window_open(group_id)
                and state and state.context and state.context[-1] is latest
                and time.time() - latest["time"] <= 1800)

    async def _do_active_chat_inner(self, group_id: int, latest=None):
        context_text = self.policy_engine.get_context_text(group_id, max_messages=150)
        if not context_text:
            logger.debug(f"No context for group {group_id}, skip active")
            return
        # 主动聊天提示词只留通用框架；人格名/规则由人格系统注入（跟随当前 Persona）
        persona_name = self.persona_manager.resolve_persona_name(group_id) if self.persona_manager else "花璃"
        for _attempt in range(3):
            if latest is not None and not self._active_turn_current(group_id, latest):
                return
            prompt = (
                f"你现在就是QQ群里的{persona_name}，正在自然地跟群友聊天。\n"
                "没有人在叫你。\n"
                "如果最近大家讨论一个话题，自然接一句，像平时一样简短而自然地说句话。\n"
                "如果群冷了，可以偶尔冒一句，简短就好。\n"
                "不要解释。\n"
                "不要说自己是AI。\n"
                "不要刻意活跃气氛。\n"
                "一句话即可，尽量短，自然。"
            )
            # 主动聊天同样过预算闸门（user_id=0=机器人主动发起）
            reply, _active_mem, denied = await self.guarded_chat(
                group_id,
                0,
                user_message=prompt,
                context=context_text,
                is_mentioned=False,
            )
            if denied:  # 预算拦截：停止主动聊天
                logger.debug(f"Active chat blocked by budget for group {group_id}")
                break
            if not reply:
                break
            if latest is not None and not self._active_turn_current(group_id, latest):
                return
            if self.policy_engine.is_duplicate_reply(group_id, first_text(reply)):
                await asyncio.sleep(1)
                continue
            success = await self._send_reply(reply, group_id=group_id)
            if success:
                self.policy_engine.record_active_chat()
                logger.info("active_chat_sent group=%s len=%d", group_id, len(reply or ""), extra={"event": "active_chat_sent"})
                break
            else:
                break

    async def guarded_chat(self, group_id: int, user_id: int, **kwargs):
        """AI 准入：AI_ENABLED=false 时不走 AI；其余委托 AiGateway（熔断/预算/人格/知识/重试）。"""
        if not getattr(self.config, "AI_ENABLED", True):
            return None, None, False
        if group_id and user_id and getattr(self, "workflows", None):
            return await self.workflows.legacy_chat(group_id, user_id, kwargs)
        return await self.ai_gateway.guarded_chat(group_id, user_id, **kwargs)
