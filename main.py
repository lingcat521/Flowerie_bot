#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import inspect
import sys
from contextlib import AsyncExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from src.adapters import make_adapters, make_instance_registry
from src.adapters.onebot.adapter import OneBotAdapter
from src.adapters.resource import build_resource_fetcher
from src.config import load_config, validate_config
from src.core.message_router import MessageRouter
from src.core.policy_engine import PolicyEngine
from src.repositories.meme_knowledge_repository import MemeKnowledgeRepository
from src.repositories.settings_repository import SettingsRepository
from src.repositories.sticker_repository import StickerRepository
from src.services.ai_client import AIClient
from src.services.blossom_memory import BlossomMemoryManager
from src.services.config_service import ConfigService
from src.services.file_parser import FileParser
from src.services.mcp_tool_manager import McpToolManager
from src.services.meme_knowledge_manager import MemeKnowledgeManager
from src.services.meme_summary import MemeSummaryService
from src.services.memory_manager import MemoryManager
from src.services.model_ping import ModelPingService
from src.services.persona_manager import PersonaManager
from src.services.prompt_manager import PromptManager
from src.services.sender import Sender
from src.services.sticker_manager import StickerManager
from src.services.web_ui import WebUIServer
from src.transport.ws_server import WebSocketServer
from src.utils.logging_setup import get_logger, init_logging
from src.utils.metrics import registry

logger = get_logger(__name__)



# 首次启动释放的 .env 模板：以 config_schema.SCHEMA 为单源（分组 + 中文说明），
# 与 Web UI 配置页同源、不会漂移；实现见 src/services/env_template.py
def _default_env_text() -> str:
    """首次释放的 .env 全文（SCHEMA 分组 + 中文说明 + Settings 默认值 + 必填占位）。"""
    from src.config import Settings
    from src.services.env_template import default_env_text

    return default_env_text(Settings)


def ensure_env_template(path: str = ".env") -> bool:
    """无 .env 时释放完整配置模板（构建产物/首次运行友好）。返回是否新建。"""
    p = Path(path)
    if p.exists():
        return False
    try:
        p.write_text(_default_env_text(), encoding="utf-8")
    except OSError:
        return False
    print(f"[startup] 未检测到 {path}，已生成完整配置模板：{Path(path).resolve()}"
          "（请填入占位项后重启，例如 DEEPSEEK_API_KEY / BOT_QQ）")
    return True


def _storage_backend(config) -> str:
    """当前存储后端（小写；缺省 sqlite）。只读一次，避免各处重复判断。"""
    return str(getattr(config, "STORAGE_BACKEND", "sqlite") or "sqlite").lower()


def _build_blossom_repository(config):
    """按 STORAGE_BACKEND 选择 Blossom Memory 的存储后端。

    - sqlite（默认）：返回 None —— 由 BlossomMemoryManager 自己建 SQLite 仓库，行为与升级前完全一致；
    - postgres：显式构造 PG 仓库交给管理器注入，**绝不静默回退 SQLite**；
      缺 DATABASE_URL 或构造失败（缺 psycopg / 连不上库）→ 抛错并给出可直接看懂的原因，启动即失败。
    """
    if _storage_backend(config) != "postgres":
        return None
    from src.repositories.postgres_blossom_repository import PostgresBlossomMemoryRepository

    database_url = str(getattr(config, "DATABASE_URL", "") or "")
    if not database_url:
        raise RuntimeError(
            "STORAGE_BACKEND=postgres 时必须配置 DATABASE_URL（Blossom Memory 不回退 SQLite）")
    try:
        return PostgresBlossomMemoryRepository(database_url)
    except Exception as exc:  # noqa: BLE001 - 启动期 fail-fast：错误信息必须能直接定位
        raise RuntimeError(
            "Blossom Memory 的 PostgreSQL 存储初始化失败（STORAGE_BACKEND=postgres，不回退 SQLite）：%s"
            % exc) from exc


async def _close_owned(close):
    """One cleanup failure must not prevent other owners from releasing resources."""
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.exception("shutdown_cleanup_failed resource=%s", close.__qualname__)


def _shutdown_report():
    logger.info("shutdown metrics=%s", registry.export_text().replace("\n", " | ")[:800],
                extra={"event": "shutdown_metrics"})
    logger.info("shutdown_finished", extra={"event": "shutdown_finished"})


async def main():
    ensure_env_template()
    config = load_config()
    # 启动横幅：text 日志格式下的第一屏（json 格式自动跳过；非终端自动去色）
    # 摘要只取非敏感项，密钥一律只显示「已配置 / 未配置」——见 src/utils/banner.py
    from src.utils.banner import print_banner, summary_lines

    print_banner(getattr(config, "LOG_FORMAT", "text"), summary=summary_lines(config))
    # P2-2：启动阶段先加载持久化配置（settings.db）覆盖 .env/代码默认，
    # 使"Persistent Config > Environment > Code Default"对**运行时组件**真正生效
    # （而非仅 UI 显示层）。合并后再做启动校验，保证最终运行配置合法。
    async with AsyncExitStack() as owned:
        owned.callback(_shutdown_report)
        settings_repo = SettingsRepository(config.SETTINGS_DB_PATH)
        owned.push_async_callback(_close_owned, settings_repo.close)
        # P2-2：启动阶段先加载持久化配置（settings.db）覆盖 .env/代码默认，
        # 使"Persistent Config > Environment > Code Default"对**运行时组件**真正生效
        # （而非仅 UI 显示层）。合并后再做启动校验，保证最终运行配置合法。
        # env_path：Web UI 保存的配置会真正写入项目根 .env（原子更新，保留注释），
        # 重启后由 pydantic-settings 读取；settings.db 保持同步（既有优先级链不变）。
        config_service = ConfigService(config, settings_repo, env_path=ConfigService.default_env_path())
        config_service.apply_persisted()
        # 启动阶段即校验配置：类型错误/必填缺失直接报错退出
        validate_config(config)
        init_logging(level=config.LOG_LEVEL, fmt=config.LOG_FORMAT)

        logger.info("花璃启动中...", extra={"event": "startup"})

        # ---- 存储后端选择（默认 SQLite；STORAGE_BACKEND=postgres 走 PG 平行实现）----
        if _storage_backend(config) == "postgres":
            from src.repositories.postgres_memory_repository import PostgresMemoryRepository
            memory_repo = PostgresMemoryRepository(config.DATABASE_URL)
        else:
            memory_repo = None
        memory_manager = MemoryManager(config.MEMORY_PATH, config.MEMORY_TTL_DAYS, config.AUDIT_LOG_PATH, config.MODEL_MEMORY_TTL_DAYS, memory_enabled=config.MEMORY_ENABLED,
                                       repository=memory_repo, audit_max_mb=config.AUDIT_LOG_MAX_MB)
        owned.push_async_callback(_close_owned, memory_manager.close)

        # ---- 花语记忆（BlossomMemory）：默认 OFF——不初始化任何模型资源（embedding/reranker/向量库）
        blossom_memory = None
        if config.BLOSSOM_MEMORY_ENABLED:
            blossom_parts = await owned.enter_async_context(AsyncExitStack())
            from src.services.blossom_memory import (
                OpenAICompatibleEmbedding,
                OpenAICompatibleRerank,
            )
            embedding = reranker = None
            if config.BLOSSOM_MEMORY_EMBEDDING_ENABLED:
                embedding = OpenAICompatibleEmbedding(
                    config.BLOSSOM_MEMORY_EMBEDDING_MODEL,
                    config.BLOSSOM_MEMORY_EMBEDDING_API_URL,
                    config.BLOSSOM_MEMORY_EMBEDDING_API_KEY,
                    dimension=config.BLOSSOM_MEMORY_VECTOR_DIMENSION)
                blossom_parts.push_async_callback(_close_owned, embedding.close)
            if config.BLOSSOM_MEMORY_RERANKER_ENABLED:
                reranker = OpenAICompatibleRerank(
                    config.BLOSSOM_MEMORY_RERANKER_MODEL,
                    config.BLOSSOM_MEMORY_RERANKER_API_URL,
                    config.BLOSSOM_MEMORY_RERANKER_API_KEY,
                    top_k=config.BLOSSOM_MEMORY_RERANK_TOP_K)
                blossom_parts.push_async_callback(_close_owned, reranker.close)
            # 存储后端与 MemoryManager 同源：postgres 时显式注入 PG 仓库（绝不静默回退 SQLite）
            blossom_repo = _build_blossom_repository(config)
            if blossom_repo is not None:
                blossom_parts.push_async_callback(_close_owned, blossom_repo.close)
            blossom_memory = BlossomMemoryManager(config, repository=blossom_repo,
                                                  embedding=embedding, reranker=reranker)
            # Ownership of the clients and injected repository now belongs to the manager.
            blossom_parts.pop_all()
        if blossom_memory is not None:
            owned.push_async_callback(_close_owned, blossom_memory.close)
        prompt_manager = PromptManager(settings_repo, max_length=config.MAX_CUSTOM_PROMPT_LENGTH)

        # 优雅管理异步资源（HTTP session / AI 客户端）
        # 出站段收敛器（任务书 §十/§十一）：客户端差异只在 Adapter 层，组合根负责注入
        from src.adapters.outgoing import make_outgoing_adapter
        _outgoing_adapter = make_outgoing_adapter(getattr(config, "CLIENT_PROFILE", ""))
        async with AIClient(config, memory_manager) as ai_client, \
                Sender(config, outgoing_adapter=_outgoing_adapter) as sender, \
                AsyncExitStack() as services, AsyncExitStack() as workers, AsyncExitStack() as ingress:
            # ---- 消息边界组合根（Phase 4）：解析器 + 现有 Sender（共享实例，不重复构造）----
            # 依赖链: Settings(config) → Sender(config) → make_adapters(BOT_QQ, sender)
            #         → OneBotEventParser + Adapters{parser, sender}
            # 契约校验：sender 不满足 MessageSender 契约 → 启动期即失败（Behavior 不变）
            adapters = make_adapters(config.BOT_QQ, sender, protocol=config.QQ_PROTOCOL)
            if adapters.sender is not sender:
                raise RuntimeError("adapters 必须复用现有的 sender 实例")
            # 多实例装配层（road.txt §三）：当前 = 单实例，parser 与 adapters 同源；
            # registry 由组合根本地持有（非全局单例），生命周期在启动/关闭处显式管理。
            instance_registry = make_instance_registry(config, parser=adapters.parser)
            sticker_repo = StickerRepository(config.STICKER_DB_PATH)
            services.push_async_callback(_close_owned, sticker_repo.close)
            sticker_manager = StickerManager(config, sticker_repo, ai_client)
            tool_manager = McpToolManager(config)
            services.push_async_callback(_close_owned, tool_manager.close)
            # 人格系统（内置预设自动播种；Group > Global > 内置默认）
            persona_manager = PersonaManager(
                settings_repo,
                default_persona_id=getattr(config, "PERSONA_DEFAULT", "flowerie"),
                max_system_prompt_length=getattr(config, "MAX_PERSONA_PROMPT_LENGTH", 8000),
                config=config,  # 动态读取 PERSONA_DEFAULT：Web UI 热更新立即生效
            )
            # 群聊梗知识（独立库，按群隔离）+ 每日总结任务
            meme_repo = MemeKnowledgeRepository(config.MEME_KNOWLEDGE_DB_PATH)
            services.push_async_callback(_close_owned, meme_repo.close)
            meme_manager = MemeKnowledgeManager(
                meme_repo,
                max_memes_per_group=getattr(config, "MAX_GROUP_MEMES", 500),
                buffer_per_group=getattr(config, "MEME_BUFFER_PER_GROUP", 1000),
            )
            policy_engine = PolicyEngine(config, memory_manager)
            from src.core.budget_manager import BudgetManager
            budget_manager = BudgetManager(config, policy_engine.global_state, sender)
            meme_summary = MemeSummaryService(
                config,
                ai_client,
                meme_manager,
                tool_manager=tool_manager,
                min_messages=getattr(config, "MEME_MIN_MESSAGES_PER_SUMMARY", 10),
                max_groups_per_run=getattr(config, "MEME_MAX_GROUPS_PER_RUN", 20),
                max_candidates=getattr(config, "MEME_MAX_SUMMARY_CANDIDATES", 20),
                interval_hours=getattr(config, "MEME_SUMMARY_INTERVAL_HOURS", 24),
                budget=budget_manager,
            )
            web_ui = None
            # 插件系统（受控插件运行时）：子进程隔离 + 权限强制 + 安全安装；
            # 事件由 MessageRouter 投递，Web UI 管理页负责安装/启用（管理员操作）
            from src.plugins.manager import PluginManager

            def _plugin_state_provider(kind, ident):
                try:
                    if kind == "group":
                        state = message_router.policy_engine.groups.get(ident)
                        return {
                            "context_len": len(state.context) if state else 0,
                            "last_activity": state.last_activity if state else 0,
                        }
                    return None
                except Exception:  # noqa: BLE001
                    return None

            # policy_engine（含 ContextManager）先于插件管理器构造：
            # 插件 SDK 的 get_context 复用现有 ContextManager（领域数据源，不重造）
            model_pings = ModelPingService(config)
            plugin_manager = PluginManager(
                config, settings_repo, sender=sender, memory_manager=memory_manager,
                state_provider=_plugin_state_provider, context_manager=policy_engine.context,
                bot_factory=OneBotAdapter,
                ai_client=ai_client,
                config_service=config_service,
                model_pings=model_pings,
            )
            from src.services.group_nicknames import GroupNicknameStore
            from src.services.group_style_rules import GroupStyleRuleStore
            group_nicknames = GroupNicknameStore(
                getattr(config, "GROUP_NICKNAMES_PATH", "./data/nicknames.json"),
                getattr(config, "BOT_NICKNAME", "花璃"))
            group_style_rules = GroupStyleRuleStore(
                getattr(config, "GROUP_STYLE_RULES_PATH", "./data/style_rules.json"))
            # v2.10：群管理控制台 + QQ空间（服务层只依赖 Adapter 能力接口，协议差异不在 core/services）
            from src.services.group_admin import GroupAdminService
            from src.services.qzone import QzoneService
            admin_adapter = OneBotAdapter(sender, context_manager=policy_engine.context)
            admin_service = GroupAdminService(admin_adapter, config)
            qzone_service = QzoneService(admin_adapter, config)
            # 网页搜索（v2.15.0）：WebSearchService 独立 httpx 客户端；
            # AI 工具层与 Web UI 共享同一实例（试搜/自检也走它）。
            from src.services.web_search import WebSearchService
            web_search_service = WebSearchService(config)
            services.push_async_callback(_close_owned, web_search_service.close)
            file_parser = FileParser(config)
            services.push_async_callback(_close_owned, file_parser.close)
            if config.WEB_UI_ENABLED:
                def _status_provider():
                    return {
                        "ws_connected": message_router.global_state.ws_connected,
                        "groups": len(message_router.policy_engine.groups),
                        "group_ids": sorted(message_router.policy_engine.groups.keys()),
                    }
                web_ui = WebUIServer(
                    config, config_service, status_provider=_status_provider,
                    tool_manager=tool_manager, persona_manager=persona_manager,
                    meme_manager=meme_manager, prompt_manager=prompt_manager,
                    plugin_manager=plugin_manager, group_nicknames=group_nicknames,
                    group_style_rules=group_style_rules,
                    admin_service=admin_service, qzone_service=qzone_service,
                    memory_manager=memory_manager, search_service=web_search_service, file_parser=file_parser,
                    model_pings=model_pings,
                )
            # 资源取数（Gate R）：三种资源形态一次接上；协议差异（OneBot /get_file、Milky 临时 URL）在 Adapter 层，
            # Core 只拿 ResourceRef，因此不认识任何协议侧的 id 字段名。
            resource_fetcher = build_resource_fetcher(
                call_api=sender.call_api,
                http_get=file_parser.fetch_url_bytes,
                max_bytes=lambda: config.MAX_FILE_DOWNLOAD_BYTES,
            )
            # 共享 AI 预算实例：聊天与每日梗总结复用同一套全局/群计数（总结不绕过预算）
            message_router = MessageRouter(
                config=config,
                ai_client=ai_client,
                memory_manager=memory_manager,
                file_parser=file_parser,
                sender=sender,
                policy_engine=policy_engine,
                prompt_manager=prompt_manager,
                sticker_manager=sticker_manager,
                tool_manager=tool_manager,
                persona_manager=persona_manager,
                meme_manager=meme_manager,
                meme_summary=meme_summary,
                budget=budget_manager,
                plugin_manager=plugin_manager,
                event_parser=adapters.parser,
                blossom_memory=blossom_memory,
                resource_fetcher=resource_fetcher,
            )
            message_router.group_nicknames = group_nicknames
            message_router.group_style_rules = group_style_rules  # 与 Web UI 共享同一 store
            # 群内管理指令（/admin /mute /unmute）：Bot 自检权限 + 调用群管能力
            message_router.commands.admin_service = admin_service
            # AI 内置工具层（v2.12.0）：QQ空间（识图选图）/ 群管理 / 记忆——模型自主调用，
            # 每个工具自带开关与权限护栏；默认全关，需显式开 AI_* 配置。
            # AI 工具层的画像读取：独立 ProfileStore（轻量 SQLite，与 PROFILE_ENABLED 解耦）
            from src.services.profile_manager import ProfileStore
            _profile_store_for_tools = ProfileStore(getattr(config, "PROFILE_DB_PATH", "./data/profiles.db"))
            services.push_async_callback(_close_owned, _profile_store_for_tools.close)
            from src.services.ai_tools import AiToolRegistry
            message_router.ai_tools = AiToolRegistry(
                config, qzone_service=qzone_service, admin_service=admin_service,
                memory_manager=memory_manager, vision=getattr(ai_client, "vision", None),
                search_service=web_search_service,
                group_admin=admin_service,
                # 画像读取用独立 ProfileStore（registry 先于 profile_service 构造；读取不依赖 PROFILE_ENABLED）
                profile_repository=_profile_store_for_tools,
                meme_manager=meme_manager,
                poke_adapter=sender,
                sticker_manager=sticker_manager,
                sender=sender)
            # 协议切换：Milky（应用端主动连 /event）优先于 OneBot（NapCat 反向/正向）
            if str(getattr(config, "QQ_PROTOCOL", "onebot") or "onebot").lower() == "milky":
                from src.transport.milky_ws_client import MilkyClient
                ws_server = MilkyClient(config, message_router)
                logger.info("协议=Milky（事件 %s）", str(getattr(config, "MILKY_EVENT_URL", "")))
            elif str(getattr(config, "NAPCAT_WS_MODE", "reverse") or "reverse").lower() == "forward":
                from src.transport.ws_forward_client import NapCatForwardClient
                ws_server = NapCatForwardClient(config, message_router)
                sender.bind_ws_sender(ws_server.send_action)  # forward 也是双向 WS，支持下行 action
                logger.info("NapCat WS 模式: forward（连接 %s）",
                            str(getattr(config, "NAPCAT_WS_URL", "") or ""))
            else:
                ws_server = WebSocketServer(config, message_router)
                sender.bind_ws_sender(ws_server.send_action)
            # SEND_VIA_WS 能力校验：WS 下行只有 reverse / forward 支持；Milky 走自己的 HTTP action
            _ws_mode = str(getattr(config, "SEND_VIA_WS", "auto") or "auto").strip().lower()
            if _ws_mode in ("true", "auto") and not hasattr(ws_server, "send_action"):
                _proto = ("Milky" if str(getattr(config, "QQ_PROTOCOL", "onebot") or "onebot").lower() == "milky"
                          else "NapCat forward")
                if _ws_mode == "true":
                    logger.warning(
                        "SEND_VIA_WS=true（仅 WS）但 %s 不支持 WS 发送，已回退 HTTP。"
                        "如需 WS 发送请切到 reverse 模式（NAPCAT_WS_MODE=reverse）", _proto,
                        extra={"event": "config_warning"})
                else:
                    logger.debug("SEND_VIA_WS=auto：%s 无 WS 下行能力，使用 HTTP", _proto)

            # 每日群聊摘要（DIGEST_ENABLED 默认关）：构造服务 + 恢复历史 checkpoint
            # （跨重启连续性）+ 把缓冲钩子注进 ContextManager；后台任务在下面注册
            daily_digest = None
            digest_store = None
            # 群友画像（PROFILE_ENABLED 默认关）：性格/喜好/个人生活/特点的长期记忆。
            # 构造轻量（一个 SQLite 库）；提取挂在中 digest 之后，注入由 AiGateway 按群读取。
            profile_service = None
            if bool(getattr(config, "PROFILE_ENABLED", False)):
                from src.services.profile_manager import MemberProfileService, ProfileStore
                profile_store = ProfileStore(getattr(config, "PROFILE_DB_PATH", "./data/profiles.db"))
                try:
                    profile_service = MemberProfileService(
                        config, ai_client, profile_store,
                        memory_manager=memory_manager, budget=budget_manager)
                except BaseException:
                    await _close_owned(profile_store.close)
                    raise
                services.push_async_callback(_close_owned, profile_service.close)
                logger.info("Member profile service started (db=%s)",
                            getattr(config, "PROFILE_DB_PATH", "./data/profiles.db"))
            message_router.profile_service = profile_service
            message_router.commands.profile_service = profile_service
            if web_ui is not None:
                web_ui._profile_service = profile_service
            if bool(getattr(config, "DIGEST_ENABLED", False)):
                from src.services.daily_digest import DailyDigestService, DigestStore
                digest_store = DigestStore(getattr(config, "DIGEST_DB_PATH", "./data/digest.db"))
                services.push_async_callback(_close_owned, digest_store.close)
                tz_name = str(getattr(config, "DIGEST_TIMEZONE", "Asia/Shanghai") or "Asia/Shanghai")
                daily_digest = DailyDigestService(
                    config, ai_client, digest_store,
                    context_manager=policy_engine.context, tz_name=tz_name,
                    profile_service=profile_service, budget=budget_manager)
                try:
                    rows = digest_store.load_all()
                    if rows:
                        policy_engine.context.restore_digest_checkpoints(
                            {gid: r[1] for gid, r in rows.items()})
                        logger.info("digest_restored groups=%d", len(rows))
                except Exception as exc:  # noqa: BLE001 - 恢复失败不影响启动
                    logger.warning("digest_restore_failed: %s", exc)
                policy_engine.context.digest_feed = daily_digest.record_message

            from src.plugins.platform_actions import PlatformActions
            plugin_manager.platform_actions = PlatformActions(
                config, profiles=profile_service, search=web_search_service, qzone=qzone_service,
                knowledge=meme_manager, personas=persona_manager, nicknames=group_nicknames,
                prompts=prompt_manager, rules=group_style_rules, memory=memory_manager,
                digest=daily_digest, stickers=sticker_manager, sender=sender,
                tasks=message_router.task_manager, settings=config_service, file_parser=file_parser,
                task_services={"daily_digest": daily_digest, "meme_summary": meme_summary},

            )
            plugin_manager.blossom_memory = blossom_memory

            # 启动后台任务（主动聊天 / 上下文备份，经 TaskManager 统一管理）
            ingress.push_async_callback(_close_owned, ws_server.shutdown)
            ingress.callback(logger.info, "shutdown_started", extra={"event": "shutdown_started"})
            workers.push_async_callback(_close_owned, message_router.stop)
            await message_router.start()
            poster = getattr(message_router, "_qzone_poster", None)
            if poster is not None:
                plugin_manager.platform_actions.task_services["qzone_auto"] = poster
            if daily_digest is not None:
                # 挂在 TaskManager 上统一取消；run_loop 自己算到下一个 00:00 的秒数
                message_router.task_manager.register("daily_digest", daily_digest.run_loop())
                logger.info("Daily digest loop started (at %02d:%02d %s)",
                            int(getattr(config, "DIGEST_AT_HOUR", 0)),
                            int(getattr(config, "DIGEST_AT_MINUTE", 0)),
                            str(getattr(config, "DIGEST_TIMEZONE", "Asia/Shanghai")))
            workers.push_async_callback(_close_owned, instance_registry.disconnect_all)
            await instance_registry.connect_all()      # 适配器实例生命周期（当前 1 个）
            # 启动插件运行时（enabled 插件；发现新插件默认 disabled）
            workers.push_async_callback(_close_owned, plugin_manager.shutdown)
            await plugin_manager.start_all()
            # Web UI（默认开启，仅监听本机回环；端口已与 WS_PORT 错开校验）
            if web_ui is not None:
                ingress.push_async_callback(_close_owned, web_ui.stop)
                try:
                    await web_ui.start()
                except OSError as exc:
                    # 默认开启后端口可能被占用：Web UI 起不来不该拖垮 bot 本体
                    logger.error(
                        "Web UI 启动失败（WEB_UI_PORT=%s 可能已被占用）：%s；bot 继续运行 —— "
                        "可改 WEB_UI_PORT，或设 WEB_UI_ENABLED=false 关闭",
                        getattr(config, "WEB_UI_PORT", 8080), exc)
                    web_ui = None

            # 先停止入口，再关闭插件和路由，最后释放它们借用的服务。
            await ws_server.run()



if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("收到退出信号 (Ctrl+C)，正在关闭...")
    except ValueError as e:
        # 配置类错误（validate_config）：给单行可读提示，不刷整段 Python 栈
        logger.error("配置错误: %s（改正后重启）", e, extra={"event": "config_error"})
        sys.exit(1)
    except Exception as e:
        logger.exception("运行异常: %s", e)
        sys.exit(1)
