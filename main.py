#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import inspect
import os
import signal
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Optional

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


class _IdleIngress:
    """存量 QQ 入口被 3.0 账号连接接管时的占位（design.md §9 第 5 条）。

    不监听、不发送；run()/shutdown() 对齐 WebSocketServer 语义（阻塞至关闭），
    send_action 返回结构化错误，让仍持有旧入口引用的调用方拿到明确失败。
    """

    def __init__(self):
        self._closed = asyncio.Event()

    async def send_action(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        return {"ok": False, "status": "failed", "retcode": -1,
                "message": "legacy ingress disabled: QQ default account served by 3.0 connection"}

    async def run(self):
        await self._closed.wait()

    async def shutdown(self):
        self._closed.set()


def _install_sigterm_handler(loop, task):
    """SIGTERM → 取消主任务，让 AsyncExitStack 正常收尾（SIGINT 由 asyncio.run 处理）。

    返回取消安装的回调；平台不支持 add_signal_handler（Windows/非主线程）时返回 None。
    """
    def _on_sigterm():
        logger.info("收到 SIGTERM，正在优雅关闭...", extra={"event": "shutdown_signal"})
        if not task.done():
            task.cancel()
    try:
        loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    except (NotImplementedError, RuntimeError, ValueError, AttributeError):
        return None
    def _remove():
        try:
            loop.remove_signal_handler(signal.SIGTERM)
        except (NotImplementedError, RuntimeError, ValueError, AttributeError):
            pass
    return _remove


async def main():
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    remove_signal_handler = _install_sigterm_handler(loop, task)
    try:
        await _main()
    finally:
        if remove_signal_handler is not None:
            remove_signal_handler()


async def _main():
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

        # ---- 3.0 账号/配置/凭据三库（design.md §9 第 1 条）----
        # 与 settings.db 同目录的 config_store.db（WAL 多连接安全）；构造函数
        # 自动建目录 + 注册内置键；生命周期随 owned 栈统一关闭。
        from src.config_store.credentials import CredentialService
        from src.config_store.store import ConfigStore
        from src.repositories.account_repository import AccountRepository

        _store_db = os.path.join(
            os.path.dirname(os.path.abspath(str(getattr(config, "SETTINGS_DB_PATH", "./data/settings.db")))),
            "config_store.db")
        account_repo = AccountRepository(_store_db)
        config_store = ConfigStore(_store_db)
        credential_service = CredentialService(_store_db)
        owned.push_async_callback(_close_owned, account_repo.close)
        owned.push_async_callback(_close_owned, config_store.close)
        owned.push_async_callback(_close_owned, credential_service.close)

        # ---- 2.x → 3.0 迁移闸门（design.md §9 第 2 条）----
        # 默认 auto：幂等（已迁移 / 无 2.x 数据 → 跳过），失败只记日志、不阻断
        # 2.x 主链路启动；FLOWERIE_MIGRATE_3X=manual 时延后到 Web UI 手动执行。
        _migrate_mode = str(os.environ.get("FLOWERIE_MIGRATE_3X", "auto") or "auto").strip().lower()
        if _migrate_mode == "manual":
            logger.info("3.0 迁移：FLOWERIE_MIGRATE_3X=manual，跳过自动迁移（可经 Web UI 手动执行）")
        else:
            try:
                from src.migration.from_2x import apply_migration, build_migration_plan

                _plan = build_migration_plan(
                    os.path.dirname(os.path.abspath(__file__)),
                    account_repo=account_repo, config_store=config_store)
                _result = apply_migration(
                    _plan, account_repo=account_repo, config_store=config_store,
                    credential_service=credential_service)
                logger.info("3.0 迁移：status=%s account=%s items=%d skipped=%d",
                            _result.status, _result.created_account_id,
                            len(_result.applied_items), len(_result.skipped))
                if _result.errors:
                    logger.warning("3.0 迁移存在错误项：%s", "; ".join(_result.errors[:3]))
            except Exception:  # noqa: BLE001 - 迁移失败不得拖垮 2.x 兼容主链路
                logger.exception("3.0 迁移异常（已跳过；2.x 主链路继续启动）")

        logger.info("花璃启动中...", extra={"event": "startup"})

        # ---- 存储后端选择（默认 SQLite；STORAGE_BACKEND=postgres 走 PG 平行实现）----
        if _storage_backend(config) == "postgres":
            from src.repositories.postgres_memory_repository import PostgresMemoryRepository
            memory_repo = PostgresMemoryRepository(config.DATABASE_URL)
        else:
            memory_repo = None
        from src.services.memory_cleanup import memory_cleanup_settings

        memory_manager = MemoryManager(config.MEMORY_PATH, config.MEMORY_TTL_DAYS, config.AUDIT_LOG_PATH, config.MODEL_MEMORY_TTL_DAYS, memory_enabled=lambda: config.MEMORY_ENABLED,
                                       repository=memory_repo, audit_max_mb=config.AUDIT_LOG_MAX_MB,
                                       cleanup_settings=lambda: memory_cleanup_settings(config_store))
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
            instance_registry = make_instance_registry(
                config, parser=adapters.parser, sender=sender)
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
            _local_roots = [os.path.join(os.getcwd(), "data")]
            for _attr in ("STICKER_DIR", "QZONE_IMAGE_DIR", "ARCHIVE_BASE_DIR", "DIGEST_EXPORT_DIR"):
                _val = str(getattr(config, _attr, "") or "").strip()
                if _val:
                    _local_roots.append(_val)
            resource_fetcher = build_resource_fetcher(
                call_api=sender.call_api,
                http_get=file_parser.fetch_url_bytes,
                max_bytes=lambda: config.MAX_FILE_DOWNLOAD_BYTES,
                local_roots=_local_roots,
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

            # ---- 3.0 多账号装配（design.md §9 第 3/4 条）----
            # 除默认 QQ 账号（仍走下面的 2.x 单账号主链路，兼容保底）外的账号，
            # 经 AccountRuntimeAssembler 装配：每账号独立连接 + 解析器 + 作用域；
            # 事件经 on_event_out 分流到 AccountRouter，回执沿原账号出站。
            # reverse_ws 账号默认走存量 ws_server 兼容路径；注入 B5a 生产装配后
            # 非 QQ 默认账号改走 MultiAccountWSServer（见下方 ws_multi 接线）。
            from src.core.account_scope import AccountRouter, AccountScope
            from src.runtime.account_assembly import (
                STATUS_ASSEMBLED,
                AccountRuntime,
                AccountRuntimeAssembler,
                router_event_handler,
            )
            from src.transport.universal_connections import UniversalConnectionManager

            _conn_manager = UniversalConnectionManager()
            _account_router = AccountRouter()

            async def _scoped_ai_call(user_message: str, context_text: str,
                                      scope: AccountScope) -> Optional[str]:
                """AccountRouter 的 AI 调用入口：直连 AIClient.chat_once（单次尝试）。

                预算/冷却由 ScopedBudget 在 router 内按会话扣减（一次预算 = 一次
                真实 API 尝试，与 guarded_chat 口径一致）；失败回 None 由 router
                记 ai_error 并退款。is_mentioned 提示位不透传（AICall 三参数契约），
                回复决策本身仍由 router 的召唤判定保证正确。
                """
                try:
                    _reply, _mem = await workflows.account_chat(scope, user_message, context_text, ai_client)
                except Exception:  # noqa: BLE001 - 单账号 AI 失败不拖停其他账号
                    logger.exception("scoped_ai_call_failed account=%s", scope.account_id)
                    return None
                return _reply

            # ---- W1 自动答复策略闸门（计划书 §三 W1；b0d §2.4-1 组合根包装口径）----
            # 策略判定建立在 B4 的 business_config API 上（business.enabled /
            # auto_reply_policy / auto_reply_targets 生效值）；闸门包在
            # _scoped_ai_call 外层——AccountRouter 内部的召唤判定/冷却/预算/
            # 上下文全部保留，被接管的只有「是否真实发起 AI 调用」。会话键经
            # 事件层包装（wrap_event_callback_with_session）沿 ContextVar 传入，
            # 不改 AICall 三参数契约、不改 B2 分发器（闸门在 router 之内的
            # AI 调用层，不是事件层）。未允许 → 返回 None，router 回执自然走
            # empty_reply（预算退款、无出站）；配置读取失败降级为不答复。
            from src.services.reply_policy import (
                runtime_can_send,
                wrap_ai_call_with_reply_policy,
                wrap_event_callback_with_session,
            )

            _w1_runtimes: dict[str, AccountRuntime] = {}  # 装配产物按账号登记（can_send 查询口）

            def _w1_can_send(account_id: str) -> bool:
                """发送能力：从该账号装配产物取（连接状态 + sender 可用性）。"""
                _rt = _w1_runtimes.get(account_id)
                return _rt is not None and runtime_can_send(_rt)

            _w1_ai_call = wrap_ai_call_with_reply_policy(
                _scoped_ai_call, config_store, can_send_of=_w1_can_send, legacy_when_disabled=True,
                on_decision=lambda key, decision: workflows.trace_policy(key, decision))
            _w1_fallback = wrap_event_callback_with_session(
                router_event_handler(_account_router, _w1_ai_call), _account_router)


            # ---- B2 业务事件接入（计划书 §三 B2）----
            # 收件存储 business.db 与三库（settings / config_store）同目录规则
            # （模仿 main.py:167-175 的三库注册），生命周期随 owned 栈统一关闭。
            # 业务分发器包在原 on_event_out（router_event_handler）外层：
            # 收件先落库 → 业务开关 → 已处理则不再走路由（无双答），
            # 关闭/未处理/业务异常一律降级交还原路由（不漏答，异常局限本账号）。
            # 插件总线投递（§二.5）也在此补齐：3.0 账号事件经 dispatch_event
            # 进插件订阅（模仿 message_router.py:192-196 的 try/except 隔离）。
            from src.repositories.business_repository import BusinessRepository
            from src.runtime.business_event_ingress import BUSINESS_TOGGLE_KEY, BusinessEventDispatcher

            _business_db = os.path.join(
                os.path.dirname(os.path.abspath(str(getattr(config, "SETTINGS_DB_PATH", "./data/settings.db")))),
                "business.db")
            _business_repository = BusinessRepository(_business_db)
            owned.push_async_callback(_close_owned, _business_repository.close)

            # B3-UI 组合根（计划书 §三 卡 B3 UI 半边 / handoff-b3 §6-1）：
            # 发件出站复用同一收件存储；WebUI 会话页经 webui_server 属性回落读取
            # （platform_services.get_business_services）。
            from src.runtime.business_outbox import BusinessOutbox

            _business_outbox = BusinessOutbox(_business_repository)

            from src.business.store import Store
            from src.runtime.workflows import Workflows

            _pg = _storage_backend(config) == "postgres"
            _work_store = Store(config.DATABASE_URL if _pg else os.path.join(
                os.path.dirname(_business_db), "workflows.db"), postgres=_pg)
            owned.push_async_callback(_close_owned, _work_store.close)
            # 业务信号记录器（v4.1）：关系/情绪/表情反馈/决策轨迹写入同一工作库。
            # 任何写入失败都在记录器内部降级，绝不影响消息主流程。
            from src.business.insight_recorder import InsightRecorder

            _insight = InsightRecorder(_work_store)
            from src.runtime.x_studio import XStudio
            x_studio = XStudio(_work_store, account_repo, credential_service, ai_client)
            owned.push_async_callback(_close_owned, x_studio.close)
            if web_ui is not None:
                web_ui.x_studio = x_studio
            workflows = Workflows(_work_store, message_router, config_store, _business_outbox,
                                  _w1_runtimes, admin_service, plugin_manager)
            workflows.business_repo = _business_repository
            _account_router.private_allowed = workflows.private_allowed
            message_router.workflows = workflows
            message_router.commands.forget_shared = workflows.forget
            message_router.assembler.on_document = workflows.stage

            def _business_toggle(account_id: str) -> bool:
                """业务总开关：account scope 覆盖 > global 兜底；未写入视为关闭。

                B4 交付 schema 登记前 BUSINESS_TOGGLE_KEY 未登记，读不到值 →
                视为关闭（显式开启才生效）；本组合根只留读取口，不定义键。
                """
                for _scope_kind, _scope_id in (("account", account_id), ("global", None)):
                    try:
                        _value = config_store.get(_scope_kind, _scope_id, BUSINESS_TOGGLE_KEY)
                    except Exception:  # noqa: BLE001 - 配置读取失败不漏答
                        logger.warning("business_toggle_read_failed account=%s", account_id)
                        return False
                    if _value is not None:
                        return str(_value).strip().lower() in ("1", "true", "yes", "on")
                return False

            _business_dispatcher = BusinessEventDispatcher(
                repo=_business_repository,
                router=_account_router,
                toggle=_business_toggle,
                business_handler=workflows.multi,
                insight=_insight,
                fallback=_w1_fallback,
                plugin_manager=plugin_manager)

            # ---- B5a 反向 WS 多账号生产装配（计划书 §三 B5；b0d §5.3 八项先决条件）----
            # MultiAccountWSServer 接入生产生命周期：独立端口
            # FLOWERIE_WS_MULTI_PORT（默认 0 自动分配），与存量 WS_PORT 错开；
            # 存量 ws_server 保持默认 QQ 账号单一所有者（下面四选一逻辑不变），
            # 本服务只服 reverse_ws 装配账号（默认 QQ 的 reverse_ws 记录仍走
            # 存量兼容路径，避免同账号双入口重复消费，b0d §5.3-1）。
            from src.runtime.account_assembly import STATUS_ASSEMBLED_REVERSE_WS
            from src.runtime.ws_multi_production import WSMultiProductionService

            _ws_multi_port_env = str(os.environ.get("FLOWERIE_WS_MULTI_PORT", "") or "").strip()
            _ws_multi_port = int(_ws_multi_port_env
                                 or int(getattr(config, "FLOWERIE_WS_MULTI_PORT", 0) or 0))
            if _ws_multi_port and _ws_multi_port == int(getattr(config, "WS_PORT", 0) or 0):
                logger.warning(
                    "FLOWERIE_WS_MULTI_PORT(%s) 与存量 WS_PORT 相同：多账号服务与存量入口"
                    "无法共用端口，请改用其他端口（0=自动分配）",
                    _ws_multi_port, extra={"event": "config_warning"})
            _ws_multi_production = WSMultiProductionService(
                account_repo=account_repo,
                config_store=config_store,
                credential_service=credential_service,
                on_event_out=_business_dispatcher.dispatch,
                host=str(getattr(config, "WS_HOST", "127.0.0.1") or "127.0.0.1"),
                port=_ws_multi_port,
                default_qq_bot_id=str(getattr(config, "BOT_QQ", "") or "").strip() or None,
            )

            _assembler = AccountRuntimeAssembler(
                account_repo, config_store, credential_service, _conn_manager,
                router=_account_router,
                on_event_out=_business_dispatcher.dispatch,
                reverse_ws_production=_ws_multi_production,
            )
            try:
                _runtimes = await _assembler.assemble_all()
            except Exception:  # noqa: BLE001 - 装配失败不拖垮 2.x 主链路
                logger.exception("account_assembly_failed（3.0 多账号链路已禁用）")
                _runtimes = []
            for _rt in _runtimes:
                _w1_runtimes[_rt.account_id] = _rt  # W1 can_send 查询口（先登记后 start_all）
                if _rt.status == STATUS_ASSEMBLED:
                    logger.info("account_assembled account=%s platform=%s",
                                _rt.account_id, _rt.platform_id)
                elif _rt.status == "failed":
                    logger.warning("account_assemble_failed account=%s error=%s",
                                   _rt.account_id, _rt.error)

            # B3-UI 组合根接线：把收件存储 / 发件出站 / 装配运行时交给 WebUI
            # （会话页列表 + 文本回复出站；runtime_resolver 返回 None 时页面
            # 如实提示「未装配出站运行时」，不假装可发送）
            if web_ui is not None:
                web_ui.workflows = workflows
                web_ui._business_repository = _business_repository
                web_ui._business_outbox = _business_outbox
                web_ui._business_runtime_resolver = _assembler.get
                web_ui._business_store = _work_store  # 洞察页：事实/决策/表情统计同库
            message_router.insight = _insight
            _account_router.insight = _insight

            # B5a：有 reverse_ws 装配账号才启动多账号服务（独立端口，与存量
            # ws_server 共存；shutdown 挂 ingress 栈，与 ws_server.shutdown
            # 同栈同纪律，连接先于路由停止）。
            _ws_multi_assembled = [rt for rt in _runtimes if rt.status == STATUS_ASSEMBLED_REVERSE_WS]
            if _ws_multi_assembled:
                try:
                    _ws_multi_port_actual = await _ws_multi_production.start()
                    ingress.push_async_callback(_close_owned, _ws_multi_production.shutdown)
                    logger.info(
                        "ws_multi_listening port=%s accounts=%s",
                        _ws_multi_port_actual, [rt.account_id for rt in _ws_multi_assembled],
                        extra={"event": "ws_multi_listening", "port": _ws_multi_port_actual})
                except Exception:  # noqa: BLE001 - 多账号服务失败不拖垮主链路
                    logger.exception("ws_multi_start_failed（反向 WS 多账号服务禁用）")
            if web_ui is not None:
                # WebUI 账号面板 / 向导的只读查询函数（面板展示属 UI 半边，b0d §5.3-7/8）
                web_ui._ws_multi_status = _ws_multi_production.status

            # 默认 QQ 账号（BOT_QQ）是否已由 3.0 装配连接接管？若接管则不启动
            # 存量 ws_server/Milky（同账号双入口会重复回复），事件改由 3.0 连接入站。
            def _qq_taken_over_by_3x(bot_qq) -> bool:
                if not str(bot_qq or "").strip():
                    return False
                for _rt in _assembler.runtimes:
                    if _rt.platform_id != "qq" or _rt.status != STATUS_ASSEMBLED:
                        continue
                    for _b in account_repo.list_bindings(_rt.account_id):
                        _ident = _b.self_identity or {}
                        if (str(_ident.get("platform") or "") == "qq"
                                and str(_ident.get("user_id") or "") == str(bot_qq).strip()):
                            return True
                return False

            _overlap_qq = _qq_taken_over_by_3x(str(getattr(config, "BOT_QQ", "") or ""))
            workflows.legacy_active = not _overlap_qq
            if _overlap_qq:
                logger.warning("QQ 默认账号（BOT_QQ=%s）已由 3.0 账号连接接管，"
                               "存量 NapCat/Milky 入口不启动（避免双入口重复回复）",
                               str(getattr(config, "BOT_QQ", "")))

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
            # 3.0 接管判定（design.md §9 第 5 条）：默认 QQ 账号已装配 3.0 连接时，
            # 存量入口让位（_IdleIngress 维持生命周期接口，事件改由 3.0 连接入站）。
            if _overlap_qq:
                ws_server = _IdleIngress()
            elif str(getattr(config, "QQ_PROTOCOL", "onebot") or "onebot").lower() == "milky":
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
                    daily_digest.on_checkpoint = workflows.digest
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
            message_router.task_manager.register("business_reminders", workflows.loop())
            message_router.task_manager.register("project_notices", workflows.notice_loop())
            message_router.task_manager.register("x_studio", x_studio.supervise())
            # 3.0 多账号连接启动（design.md §9 第 5 条）：workers 栈注册停止回调，
            # 先于 message_router 停止（连接先断，避免新事件涌入已停的路由）；
            # 只有装配成功的账号才启动，失败/跳过账号不连（隔离不变式）。
            _assembled = [rt for rt in _assembler.runtimes if rt.status == STATUS_ASSEMBLED]
            if _assembled:
                workers.push_async_callback(_close_owned, _assembler.stop_all)
                # http_webhook 账号的事件入站接收端（design.md §4；w8-stage6
                # 缺陷 A 的组合根补件）：只在有 http_webhook 装配账号时启动，
                # 端口默认 0 自动分配（FLOWERIE_WEBHOOK_PORT 可固定）。
                _webhook_server = None
                if any(rt.connection is not None and rt.connection.transport_kind == "http_webhook"
                       for rt in _assembled):
                    from src.transport.webhook_ingress import WebhookIngressServer

                    _webhook_token = str(getattr(config, "WS_TOKEN", "") or "").strip()
                    if not _webhook_token:
                        # fail closed：无共享 token 时不启动 webhook 入站，避免伪造事件注入
                        logger.error(
                            "webhook_ingress_disabled_no_token：配置了 http_webhook 账号但 WS_TOKEN 为空，"
                            "入站端点未启动（请配置 WS_TOKEN）",
                            extra={"event": "webhook_ingress_disabled"})
                    else:
                        _webhook_server = WebhookIngressServer(
                            _conn_manager,
                            host=str(getattr(config, "WS_HOST", "127.0.0.1") or "127.0.0.1"),
                            port=int(getattr(config, "FLOWERIE_WEBHOOK_PORT", 0) or 0),
                            routes_by_path=_assembler.webhook_routes(),
                            required_token=_webhook_token)
                        try:
                            await _webhook_server.start()
                            ingress.push_async_callback(_close_owned, _webhook_server.stop)
                            logger.info("webhook_ingress_listening port=%s",
                                        _webhook_server.actual_port,
                                        extra={"event": "webhook_ingress_listening",
                                               "port": _webhook_server.actual_port})
                        except Exception:  # noqa: BLE001 - 接收端失败不拖垮主链路
                            logger.exception("webhook_ingress_start_failed")
                            _webhook_server = None
                try:
                    await _assembler.start_all()
                    # 按连接实际状态记日志：start_all 只是发起连接，异步握手完成前
                    # connection.state 可能仍是 connecting/degraded——无条件记
                    # account_online 会把「未连上」报成「在线」（可观测性失真，
                    # 由 wa-regression [TXT] boot 实测指出）。online 才记
                    # account_online，否则记 account_connecting。
                    for _rt in _assembled:
                        _state = getattr(getattr(_rt, "connection", None), "state", None)
                        if _state == "online":
                            logger.info("account_online account=%s platform=%s",
                                        _rt.account_id, _rt.platform_id,
                                        extra={"event": "account_online",
                                               "account_id": _rt.account_id,
                                               "platform_id": _rt.platform_id})
                        else:
                            logger.info("account_connecting account=%s platform=%s state=%s",
                                        _rt.account_id, _rt.platform_id, _state,
                                        extra={"event": "account_connecting",
                                               "account_id": _rt.account_id,
                                               "platform_id": _rt.platform_id,
                                               "state": _state})
                except Exception:  # noqa: BLE001 - 连接失败不拖垮 2.x 主链路
                    logger.exception("account_connections_start_failed")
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
    except asyncio.CancelledError:
        logger.info("收到退出信号 (SIGTERM)，已优雅关闭")
    except ValueError as e:
        # 配置类错误（validate_config）：给单行可读提示，不刷整段 Python 栈
        logger.error("配置错误: %s（改正后重启）", e, extra={"event": "config_error"})
        sys.exit(1)
    except Exception as e:
        logger.exception("运行异常: %s", e)
        sys.exit(1)
