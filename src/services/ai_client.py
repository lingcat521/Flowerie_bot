import json
from pathlib import Path
from typing import Any, List, Optional, Tuple

import httpx

from src.business.models import compose_job, select_model
from src.business.privacy import current_view
from src.config import Settings
from src.services import reply_parser
from src.services.memory_manager import MemoryManager
from src.services.multimodal import build_user_content, native_vision_active
from src.services.prompt_builder import build_system_prompt
from src.services.toxic_detector import ToxicDetector
from src.services.vision import VisionService
from src.utils.llm_headers import auth_headers
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 连接池配置（fix.txt ⑥，依据本地合成 benchmark）：
#: 服务端启用 TCP_NODELAY 时（生产 HTTP 服务的默认配置），keepalive 把 20 次串行请求
#: 从 412.8 ms 降到 125.5 ms（RTT≈0）、从 1914.4 ms 降到 206.8 ms（RTT=80 ms），
#: 连接数 20 → 1；服务端未设 NODELAY 时反而更慢（延迟 ACK），故保留 keepalive_expiry=30s
#: 限制复用，并在服务端显式/静默关闭连接的实验里确认 httpx 会自动新建连接（无错误）。
HTTP_KEEPALIVE_CONNECTIONS = 5
HTTP_KEEPALIVE_EXPIRY = 30.0
HTTP_LIMITS = httpx.Limits(max_connections=16,
                           max_keepalive_connections=HTTP_KEEPALIVE_CONNECTIONS,
                           keepalive_expiry=HTTP_KEEPALIVE_EXPIRY)


class AIClient:
    def __init__(self, config: Settings, memory_manager: MemoryManager):
        self.config = config
        self.memory_manager = memory_manager
        self.client: Optional[httpx.AsyncClient] = None
        # 拆分后的职责服务（防上帝类）：视觉识图 / 引战检测
        self.vision = VisionService(config, lambda: self.client)
        self.toxic = ToxicDetector(config, lambda: self.client)

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            http2=False,
            timeout=httpx.Timeout(connect=20, read=60, write=20, pool=20),
            limits=HTTP_LIMITS,
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.client:
            await self.client.aclose()

    async def close(self):
        if self.client:
            await self.client.aclose()

    async def chat_once(
        self,
        user_message: str,
        context: str,
        user_id: Optional[int] = None,
        group_id: Optional[int] = None,
        is_mentioned: bool = False,
        custom_prompt: str = "",
        persona_text: str = "",
        meme_context: str = "",
        retrieved_memory: str = "",
        bot_nickname: str = "",
        group_style_rules: str = "",
        default_nickname: str = "花璃",
        tools: Optional[list] = None,
        tool_caller=None,
        max_tool_calls: int = 5,
        max_tokens: Optional[int] = None,
        tool_quota: Optional[dict] = None,
        profile_context: str = "",
        images: tuple[str | Path, ...] = (),
        purpose: str = "chat",
    ) -> Tuple[Optional[str], Optional[str]]:
        """单次真实 API 尝试，返回 (reply_text, memory_update)。内部不重试。

        重试由上层 AI 准入层（MessageRouter.guarded_chat）负责，且每次重试都重新
        过预算闸门——保证 一次预算 = 一次真实 API 尝试。

        persona_text：组合好的人格块（PersonaManager.compose_system_prompt 输出；
        为空时回退内置默认人格）。meme_context：本群检索到的梗/黑话知识块
        （不可信上下文知识；为空则不注入）。
        """
        self._api_backoff = 0.0  # 429 时置为更长退避，供准入层重试等待
        self._retryable = True  # 本次失败是否值得重试（4xx 业务错误置 False）
        standalone = purpose in ("editorial", "digest", "profile")
        if standalone:
            tools, images = None, ()
        elif (view := current_view.get()) is not None:
            if getattr(self.config, "AI_MEMORY_ENABLED", True):
                view.attach("群友画像", profile_context)
                view.attach("相关群聊片段", retrieved_memory)
            profile_context = retrieved_memory = ""
            tools, tool_caller = view.wrap(tools, tool_caller)
            if tool_quota is None:
                max_tool_calls = max(0, int(getattr(self.config, "MCP_MAX_TOOL_CALLS", 5)))
        # 工具调用（MCP）：有 tools、提供 tool_caller 且额度 > 0 时走多轮工具循环。
        # max_tool_calls 是"一次 logical request 的硬上限"：tool_quota 由准入层在
        # 逻辑请求开始时创建并跨 retry 复用，重试不会重新获得新额度。
        if tools and tool_caller is not None and int(max_tool_calls) > 0:
            quota = tool_quota if tool_quota is not None else {"max": int(max_tool_calls), "used": 0}
            try:
                return await self._chat_with_tools(
                    user_message, context, user_id, group_id, is_mentioned,
                    custom_prompt, tools, tool_caller, quota,
                    persona_text=persona_text, meme_context=meme_context,
                    retrieved_memory=retrieved_memory,
                    bot_nickname=bot_nickname, default_nickname=default_nickname,
                    group_style_rules=group_style_rules, profile_context=profile_context, images=images,
                )
            except Exception as e:  # noqa: BLE001 - 工具路径异常收敛为失败返回 None
                logger.warning("AI tool path error: %s", e)
                return None, None
        if not context or len(context.strip()) < 5:
            context = "（暂无历史聊天记录）"

        if standalone:
            user_message, system_prompt = compose_job(self.config, purpose, user_message)
        else:
            user_message, system_prompt = self._prepare_chat_inputs(
                user_message, context, user_id, group_id, custom_prompt, is_mentioned,
                persona_text=persona_text, meme_context=meme_context,
                retrieved_memory=retrieved_memory,
                bot_nickname=bot_nickname, default_nickname=default_nickname,
                group_style_rules=group_style_rules, profile_context=profile_context)

        # 多模态组装（拆到 multimodal.py：本地图 base64 / GIF 首帧 / 多段 content）
        _user_content = build_user_content(user_message, images)
        _vision_budget = int(getattr(self.config, "VISION_CHAT_MAX_TOKENS", 4000) or 4000) if isinstance(_user_content, list) else 0
        _max_tokens = _vision_budget or (max_tokens or int(getattr(self.config, "DEEPSEEK_MAX_TOKENS", 200) or 200))

        payload = {
            "model": select_model(self.config, "vision" if images else purpose),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": _user_content},
            ],
            "temperature": 0.7,
            "max_tokens": _max_tokens,
            "top_p": 0.9,
            "frequency_penalty": 0.5,
            "presence_penalty": 0.5
        }
        headers = auth_headers(self.config.DEEPSEEK_API_KEY)

        try:
            logger.debug("api_call_started user=%s group=%s msg_len=%d", user_id, group_id, len(user_message))
            r = await self.client.post(
                self.config.DEEPSEEK_API_URL,
                headers=headers,
                json=payload,
            )
            if r.status_code != 200:
                logger.error("DeepSeek API HTTP %s: %s", r.status_code, r.text[:200])
                # 429 限流：告知准入层用更长退避重试（重试在准入层，每次过预算）
                if r.status_code == 429:
                    self._api_backoff = 8.0
                # 4xx 业务错误（401/400/404 等）重试无意义：标记不可重试，避免无效重试和重复扣费
                elif 400 <= r.status_code < 500:
                    self._retryable = False
                return None, None

            data = r.json()
            # 只记录 usage 计数，不记录完整响应正文（隐私）
            usage = (data or {}).get("usage") or {}
            if isinstance(usage, dict):
                logger.info(
                    "ai_tokens prompt=%s completion=%s total=%s",
                    usage.get("prompt_tokens", "-"), usage.get("completion_tokens", "-"), usage.get("total_tokens", "-"),
                    extra={"event": "ai_tokens"},
                )
            if "choices" in data and len(data["choices"]) > 0:
                content = (data["choices"][0].get("message") or {}).get("content")
                content = (content or "").strip()
                if not content:
                    logger.warning("API returned empty content")
                    return None, None
                if standalone:
                    return content, None
                if (view := current_view.get()) is not None and view.blocks(content):
                    return "这部分不适合在群里展开。", None
                return self._parse_reply_content(content)
            else:
                logger.error(f"API unexpected response: {data}")
                return None, None
        except (httpx.HTTPError, httpx.TimeoutException, ConnectionError) as e:
            logger.error(f"API network error: {e}")
            return None, None
        except Exception as e:
            logger.exception(f"API unknown error: {e}")
            return None, None

    async def _chat_with_tools(
        self,
        user_message: str,
        context: str,
        user_id: Optional[int],
        group_id: Optional[int],
        is_mentioned: bool,
        custom_prompt: str,
        tools: list,
        tool_caller,
        tool_quota: dict,
        persona_text: str = "",
        meme_context: str = "",
        retrieved_memory: str = "",
        bot_nickname: str = "",
        group_style_rules: str = "",
        default_nickname: str = "花璃",
        profile_context: str = "",
        images: tuple[str | Path, ...] = (),
    ) -> Tuple[Optional[str], Optional[str]]:
        """多轮工具调用（MCP）：模型判断 → 工具执行 → 再请求，直到无工具调用或额度用尽。

        额度语义（P2-1 修复）：
        - tool_quota = {"max": MCP_MAX_TOOL_CALLS, "used": N} 是"一次 logical AI
          request"的硬上限，按**实际工具执行次数**计数（不再按轮）。
        - 同一轮模型可能返回多个 tool_calls：只执行到剩余额度为止，超出部分
          追加"已跳过"的 tool 占位消息（保持对话格式合法），绝不突破上限。
        - 额度由准入层在逻辑请求开始时创建并跨 retry 复用：重试不会重置额度。
        - 额度用尽后仍必发一轮收尾请求让模型基于已有结果回答，不吞回答机会。
        """
        if not context or len(context.strip()) < 5:
            context = "（暂无历史聊天记录）"
        user_message, system_prompt = self._prepare_chat_inputs(
            user_message, context, user_id, group_id, custom_prompt, is_mentioned,
            persona_text=persona_text, meme_context=meme_context,
            retrieved_memory=retrieved_memory,
            bot_nickname=bot_nickname, default_nickname=default_nickname,
            group_style_rules=group_style_rules, profile_context=profile_context)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": build_user_content(user_message, images)},
        ]

        max_tool_calls = int(tool_quota.get("max", 0))
        if max_tool_calls <= 0:
            return None, None
        final_content = await self.chat_with_messages(
            messages, tools=tools, tool_caller=tool_caller, tool_quota=tool_quota,
            group_id=group_id, user_id=user_id)
        if final_content is None:
            return None, None
        view = current_view.get()
        if view is not None and view.blocks(final_content):
            return "这部分不适合在群里展开。", None
        return self._parse_reply_content(final_content)

    async def chat_with_messages(self, messages: list, tools: Optional[list] = None,
                                 tool_caller=None, tool_quota: Optional[dict] = None,
                                 group_id: Optional[int] = None,
                                 user_id: Optional[int] = None) -> Optional[str]:
        """通用多轮 LLM 对话（含可选 MCP 工具循环），返回最终回复文本。

        与聊天路径共用同一套请求与额度语义：
        - tools 与 tool_caller 齐全且额度 > 0 时，模型可自主决定是否调用工具
          （MCP search 等；模型判断"是否真的需要外部搜索"，不强制搜索）
        - tool_quota = {"max", "used"} 为本次 logical request 的工具调用硬上限
        - 额度用尽后仍发一轮收尾请求让模型基于已有结果回答
        - 任意请求失败返回 None（调用方按降级策略处理）
        供 MemeSummaryService（每日梗总结的 MCP 辅助检索）等复用。
        """
        headers = auth_headers(self.config.DEEPSEEK_API_KEY)

        async def _request(include_tools: bool = True) -> dict:
            payload = {
                "model": select_model(self.config, "tools"),
                "messages": messages,
                "temperature": 0.7,
                "max_tokens": 1024,
                "top_p": 0.9,
            }
            # 收尾请求不带 tools：额度已尽，模型必须直接回答，不能再发起工具调用
            if include_tools and tools:
                payload["tools"] = tools
            try:
                r = await self.client.post(self.config.DEEPSEEK_API_URL, headers=headers, json=payload)
                if r.status_code != 200:
                    logger.error("DeepSeek API HTTP %s: %s", r.status_code, r.text[:200])
                    if r.status_code == 429:
                        self._api_backoff = 8.0
                    elif 400 <= r.status_code < 500:
                        self._retryable = False
                    return {"error": True}
                data = r.json()
            except (ValueError, TypeError) as e:
                logger.error("API invalid response: %s", e)
                return {"error": True}
            except Exception as e:  # noqa: BLE001
                logger.error("API network error: %s", e)
                return {"error": True}
            if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
                logger.error("API unexpected response: %s", str(data)[:200])
                return {"error": True}
            first = data["choices"][0]
            msg = first.get("message") if isinstance(first, dict) else None
            return msg if isinstance(msg, dict) else {}
        use_tools = bool(tools) and tool_caller is not None
        max_tool_calls = int((tool_quota or {}).get("max", 0)) if use_tools else 0
        if use_tools and max_tool_calls > 0:
            # 工具循环：按实际调用次数硬上限（P2-1）
            while int(tool_quota.get("used", 0)) < max_tool_calls:
                msg = await _request()
                if msg.get("error"):
                    return None
                tool_calls = msg.get("tool_calls") or []
                if not isinstance(tool_calls, list):
                    tool_calls = []
                if not tool_calls:
                    return msg.get("content") or ""
                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
                quota_exhausted = False
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    name = fn.get("name", "")
                    tc_id = tc.get("id", "")
                    if int(tool_quota.get("used", 0)) >= max_tool_calls:
                        # 额度耗尽：不执行，追加占位 tool 消息保持对话格式合法
                        logger.warning("mcp_tool_call_skipped tool=%s quota_exhausted", name,
                                       extra={"event": "mcp_tool_call_skipped", "tool": name})
                        messages.append({
                            "role": "tool", "tool_call_id": tc_id,
                            "content": "[工具调用已跳过：本轮工具调用次数已达上限]",
                        })
                        quota_exhausted = True
                        continue
                    raw_args = fn.get("arguments")
                    try:
                        args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
                    except (json.JSONDecodeError, TypeError, ValueError):
                        args = {}
                    args = args if isinstance(args, dict) else {}
                    tool_quota["used"] = int(tool_quota.get("used", 0)) + 1
                    logger.info(
                        "ai_tool_call_started tool=%s group=%s user=%s used=%d/%d",
                        name, group_id, user_id, tool_quota["used"], max_tool_calls,
                        extra={"event": "ai_tool_call_started", "tool": name,
                               "group_id": group_id, "user_id": user_id,
                               "used": tool_quota["used"], "max": max_tool_calls},
                    )
                    try:
                        result = await tool_caller(name, args)
                    except Exception as e:  # noqa: BLE001 - 单次工具异常回填错误文本继续循环
                        logger.warning("ai_tool_call_error tool=%s err=%s", name, e)
                        result = f"工具调用失败：{type(e).__name__}"
                    ok_flag = not str(result or "").startswith(("工具不可用", "工具 ", "[工具调用已跳过"))
                    logger.info(
                        "ai_tool_call_completed tool=%s ok=%s group=%s user=%s used=%d/%d",
                        name, ok_flag, group_id, user_id, tool_quota["used"], max_tool_calls,
                        extra={"event": "ai_tool_call_completed", "tool": name,
                               "ok": ok_flag, "group_id": group_id, "user_id": user_id,
                               "used": tool_quota["used"], "max": max_tool_calls},
                    )
                    messages.append({"role": "tool", "tool_call_id": tc_id, "content": result})
                if quota_exhausted or int(tool_quota.get("used", 0)) >= max_tool_calls:
                    break

            # 收尾请求（额度用尽：不带 tools，模型必须基于已有结果直接回答，绝不吞回答机会）
            logger.warning("mcp max tool calls reached (%d)", max_tool_calls)
            msg = await _request(include_tools=False)
            if msg.get("error"):
                return None
            return msg.get("content") or ""

        # 无工具路径
        msg = await _request()
        if msg.get("error"):
            return None
        return msg.get("content") or ""

    def _prepare_chat_inputs(self, user_message: str, context: str,
                              user_id: Optional[int], group_id: Optional[int],
                              custom_prompt: str, is_mentioned: bool,
                              persona_text: str = "", meme_context: str = "",
                              retrieved_memory: str = "", bot_nickname: str = "",
                              default_nickname: str = "花璃",
                              group_style_rules: str = "",
                              profile_context: str = ""):
        """预处理委托 PromptBuilder（system prompt 组装已拆为独立模块）。"""
        return build_system_prompt(
            self.config, self.memory_manager, user_message, context,
            user_id, group_id, custom_prompt, is_mentioned,
            persona_text=persona_text, meme_context=meme_context,
            retrieved_memory=retrieved_memory,
            bot_nickname=bot_nickname, default_nickname=default_nickname,
            group_style_rules=group_style_rules, profile_context=profile_context)

    @staticmethod
    def extract_multi_messages(text: str) -> Optional[List[str]]:
        """从模型输出提取「多条消息」结构；不合法一律 None（调用方降级单条）。

        只认完整 JSON 对象（形如 {"messages": [...]}，允许外层带 json 代码围栏）。
        换行/标点切分见 reply_splitter（v2.6.0 Layer A）；多条结构只认完整 JSON。
        """
        return reply_parser.extract_multi_messages(text)

    def _parse_reply_content(self, content: str) -> Tuple[Optional[Any], Optional[str]]:
        """解析模型回复：剥离记忆指令，返回 (reply_text, memory_update)。

        实现见 src/services/reply_parser.py（纯函数，可独立测试）。
        """
        return reply_parser.parse_reply_content(content, self.config)


    # ---------- AI 引战检测 ----------
    async def is_toxic(self, text: str) -> bool:
        """引战检测（委托 ToxicDetector：关键词预检 + AI 二次确认）。"""
        return await self.toxic.is_toxic(text)

    # ---------- 视觉识图（委托 VisionService） ----------
    async def describe_image(self, image_url: str) -> Optional[str]:
        """下载图片并调用视觉模型识别，返回一句话描述；失败返回 None。"""
        return await self.vision.describe_image(image_url)

    async def describe_image_file(self, file_path: str) -> Optional[str]:
        """描述本地图片文件（表情包索引用），失败返回 None。

        路由：主聊天模型原生支持识图（VISION_ROUTE_MODE）时用主模型直看，
        否则走外部视觉模型。
        """
        if native_vision_active(self.config):
            return await self.vision.describe_image_native(file_path)
        return await self.vision.describe_image_file(file_path)

