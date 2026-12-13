"""账号会话页正文渲染（B3 UI 半边，纯新增模块，零 JS，appearance-盲）。

契约源：docs/3.1 计划书 §三 卡 B3 + §4.3 参照页映射表（账号会话页），
b0b 关键结论「正文渲染器 appearance-盲」——本模块只输出 body_html，
外观（主题 / 背景 / 玻璃）一律由壳层 ``platform_pages.render_platform_page``
经 ``platform_router._page()`` 注入，本模块不接收外观参数。

只取页面渲染所需的数据视图：会话记录 / 消息记录 / 操作记录 / 预览映射；
**不查库、不造假**：无数据时如实渲染空态（``_empty_hint`` / ``empty_state``），
未装配业务收件流时如实标注不可用（不假装可用）。

组件只复用 panel.css 既有类（``.group`` / ``.row`` / ``.btn`` / ``.badge``
/ ``.hint`` / ``.mcp-card`` / ``.msg`` / ``.actions-row``），不新增 CSS。
界面文本全部经请求级 i18n 上下文 ``ctx.tr``（``inbox.*`` 资源键，
L1 目录布局 ``locales/inbox/<locale>.po``）；用户内容（账号名、外部 ID、
上游消息 ID、错误明细、消息正文）保持原义不进资源，以参数或直渲染传入。

账号业务操作由上层路由按平台挂接。
"""

from __future__ import annotations

import html as _html
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

from src.identity.models import AccountRecord, PlatformRecord
from src.identity.session import SessionKey
from src.repositories.business_repository import (
    BusinessMessageRecord,
    BusinessOperationRecord,
    BusinessSessionRecord,
)
from src.services.i18n import DEFAULT_LOCALE, I18nContext, build_context, current
from src.services.webui_render.platform_pages import (
    ACCOUNT_PAGE_CHATS,
    _empty_hint,
    account_page_url,
)

__all__ = [
    "chats_base_url",
    "chat_session_url",
    "render_chat_detail",
    "render_chats_list",
    "render_chats_not_wired",
    "render_chats_pending",
]

#: 待核对子页路径段（注册顺序先于 ``{session_key}`` 动态路由，字面量优先匹配）
PENDING_PAGE = "pending"

#: 会话页列表每页条数（B3-UI 首版；列表本身带分页游标，不过度加载）
SESSIONS_PAGE_SIZE = 20
PENDING_PAGE_SIZE = 100


def _esc(value) -> str:
    return _html.escape("" if value is None else str(value))


def _ctx() -> I18nContext:
    """请求级 i18n 上下文；未绑定（离线渲染 / 旧测试）回落宿主默认语言。

    与 ``appearance.py`` 同一范式：从不设置进程级语言（L1 §5.3-1 硬约束）。
    """
    return current() or build_context(locale=DEFAULT_LOCALE)


def chats_base_url(platform_id: str, account_id: str) -> str:
    """账号会话页 URL：``/panel/platforms/{platform}/accounts/{account}/chats``。"""
    return account_page_url(platform_id, account_id, ACCOUNT_PAGE_CHATS)


def chat_session_url(platform_id: str, account_id: str, composite: str) -> str:
    """会话详情 URL：``{chats}/<composite>``。

    composite 含 ``|``，按段整体 percent-encode（``safe=''``）；aiohttp 路由
    在解码后的 path 上匹配，match_info 还原为原始 composite。
    """
    return f"{chats_base_url(platform_id, account_id)}/{quote(composite, safe='')}"


def _reply_url(platform_id: str, account_id: str, composite: str) -> str:
    return f"{chat_session_url(platform_id, account_id, composite)}/reply"


def _pending_url(platform_id: str, account_id: str) -> str:
    return f"{chats_base_url(platform_id, account_id)}/{PENDING_PAGE}"


def _type_label(ctx: I18nContext, conversation_type: str) -> str:
    return ctx.tr(f"inbox.chats.type_{conversation_type or 'group'}")


def _state_badge(ctx: I18nContext, business_state: str) -> str:
    """业务状态徽标：open=待处理（自动）、taken=人工处理中（W2 接管后），沿用既有徽标样式。"""
    label = ctx.tr(f"inbox.chats.state_{business_state or 'open'}")
    css = {"open": "", "taken": " warn", "resolved": " ok", "closed": ""}.get(business_state, "")
    return f'<span class="badge{css}">{_esc(label)}</span>'


def _format_time(ctx: I18nContext, timestamp: float) -> str:
    try:
        return ctx.format_datetime(datetime.fromtimestamp(float(timestamp or 0.0), tz=timezone.utc))
    except OverflowError, OSError, ValueError:
        return _esc(timestamp)


def _pending_link(ctx: I18nContext, platform_id: str, account_id: str, count: int) -> str:
    return (
        f'<a class="btn small" href="{_esc(_pending_url(platform_id, account_id))}">'
        f"{_esc(ctx.tr('inbox.chats.pending_link', count=int(count or 0)))}</a>"
    )


# --- 会话列表 ---


def _next_page_link(ctx: I18nContext, base: str, cursor: tuple[float, str]) -> str:
    when, key = cursor
    return (
        '<div class="actions-row">'
        f'<a class="btn small" href="{_esc(base)}?before_ts={quote(str(when))}'
        f'&amp;before_key={quote(key, safe="")}">{_esc(ctx.tr("inbox.chats.next_page"))}</a></div>'
    )


def render_chats_list(
    account: AccountRecord,
    platform: PlatformRecord,
    sessions: Sequence[BusinessSessionRecord],
    *,
    last_messages: Mapping[str, Optional[BusinessMessageRecord]] = (),
    next_cursor: Optional[tuple[float, str]] = None,
    pending_count: int = 0,
) -> str:
    """会话列表正文：分页游标（``list_sessions_by_account`` 的 cursor 协议）。"""
    ctx = _ctx()
    base = chats_base_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>{_esc(ctx.tr("inbox.chats.legend", account=account.display_name))}</legend>',
        f'<div class="hint">{_esc(ctx.tr("inbox.chats.hint"))}</div>',
        f'<div class="actions-row">{_pending_link(ctx, platform.platform_id, account.account_id, pending_count)}</div>',
    ]
    if not sessions:
        parts.append(_empty_hint(ctx.tr("inbox.chats.empty")))
    for record in sessions:
        composite = record.session_key
        last = (last_messages or {}).get(composite)
        preview = _esc(last.text) if last is not None else _esc(ctx.tr("inbox.chats.no_preview"))
        detail = chat_session_url(platform.platform_id, account.account_id, composite)
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head">'
            f'<a href="{_esc(detail)}"><b>{_esc(_type_label(ctx, record.conversation_type))}'
            f" {_esc(record.external_id)}</b></a>"
            f"{_state_badge(ctx, record.business_state)}"
            f'<a class="btn small" href="{_esc(detail)}">{_esc(ctx.tr("inbox.chats.open_button"))}</a></div>'
            f'<div class="mcp-card-meta">{_esc(ctx.tr("inbox.chats.last_active", time=_format_time(ctx, record.last_active_at)))}'
            f" · session_key=<code>{_esc(composite)}</code></div>"
            f'<div class="mcp-card-meta">{preview}</div></div>'
        )
    if next_cursor is not None:
        parts.append(_next_page_link(ctx, base, next_cursor))
    parts.append("</fieldset>")
    return "".join(parts)


# --- 会话详情（消息流 + 回复表单 + 回执三态） ---


def _message_card(ctx: I18nContext, message: BusinessMessageRecord) -> str:
    direction = message.direction if message.direction in ("inbound", "outbound", "echo") else "inbound"
    label = ctx.tr(f"inbox.chats.dir_{direction}")
    css = " ok" if direction == "outbound" else (" warn" if direction == "echo" else "")
    text = _esc(message.text).replace("\n", "<br>")
    upstream = (
        f" · upstream_message_id=<code>{_esc(message.upstream_message_id)}</code>"
        if message.upstream_message_id
        else ""
    )
    return (
        f'<div class="mcp-card"><div class="mcp-card-head">'
        f'<span class="badge{css}">{_esc(label)}</span><b>{_esc(message.source)}</b></div>'
        f'<div class="mcp-card-meta">{_format_time(ctx, message.created_at)}'
        f" · message_id=<code>{_esc(message.message_id)}</code>{upstream}</div>"
        f'<div class="mcp-card-meta">{text}</div></div>'
    )


def _receipt_banner(ctx: I18nContext, receipt: Mapping[str, Any]) -> str:
    """回执三态 + 重复提交 + 表单校验：accepted→成功；unknown→待核对；failed→失败；
    duplicate→已提交过未重发；empty→回复内容为空；no_runtime→运行时未装配。"""
    state = str(receipt.get("state") or "")
    if state == "accepted":
        text = ctx.tr("inbox.chats.receipt_accepted", upstream=receipt.get("upstream_message_id") or "")
        return f'<div class="msg ok">{_esc(text)}</div>'
    if state == "failed":
        text = ctx.tr("inbox.chats.receipt_failed", detail=receipt.get("detail") or "")
        return f'<div class="msg err">{_esc(text)}</div>'
    if state == "unknown":
        text = ctx.tr("inbox.chats.receipt_unknown")
        return f'<div class="msg"><span class="badge warn">{_esc(text)}</span></div>'
    if state == "duplicate":
        text = ctx.tr("inbox.chats.receipt_duplicate")
        return f'<div class="msg"><span class="badge">{_esc(text)}</span></div>'
    if state == "empty":
        return f'<div class="msg err">{_esc(ctx.tr("inbox.chats.reply_empty_error"))}</div>'
    if state == "no_runtime":
        return f'<div class="msg err">{_esc(ctx.tr("inbox.chats.no_runtime"))}</div>'
    return ""


def render_chat_detail(
    account: AccountRecord,
    platform: PlatformRecord,
    session: BusinessSessionRecord,
    messages: Sequence[BusinessMessageRecord],
    *,
    reply_target: str = "",
    operation_key: str = "",
    receipt: Optional[Mapping[str, Any]] = None,
    pending_count: int = 0,
) -> str:
    """会话详情正文：消息流 + 文本回复表单（POST 同一会话路由下的 /reply）。"""
    ctx = _ctx()
    composite = session.session_key
    back = chats_base_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>{_esc(ctx.tr("inbox.chats.detail_legend"))}</legend>',
        f'<div class="actions-row">'
        f'<a class="btn small" href="{_esc(back)}">{_esc(ctx.tr("inbox.chats.back_list"))}</a>'
        f"{_pending_link(ctx, platform.platform_id, account.account_id, pending_count)}</div>",
        f'<div class="mcp-card"><div class="mcp-card-head">'
        f"<b>{_esc(_type_label(ctx, session.conversation_type))} {_esc(session.external_id)}</b>"
        f"{_state_badge(ctx, session.business_state)}</div>"
        f'<div class="mcp-card-meta">session_key=<code>{_esc(composite)}</code>'
        f" · {_esc(ctx.tr('inbox.chats.last_active', time=_format_time(ctx, session.last_active_at)))}</div></div>",
    ]
    if receipt:
        parts.append(_receipt_banner(ctx, receipt))
    if not messages:
        parts.append(_empty_hint(ctx.tr("inbox.chats.no_messages")))
    for message in messages:
        parts.append(_message_card(ctx, message))
    if platform.platform_id == "instagram" and session.conversation_type == "private":
        parts.append("</fieldset>")
        return "".join(parts)
    parts.append(
        f'<form method="post" action="{_esc(_reply_url(platform.platform_id, account.account_id, composite))}">'
        f'<input type="hidden" name="operation_key" value="{_esc(operation_key)}">'
        '<input type="hidden" name="draft_version" value="1">'
        f'<input type="hidden" name="target" value="{_esc(reply_target)}">'
        '<div class="row"><label class="row-info" for="reply-text"><span class="row-title">'
        f"{_esc(ctx.tr('inbox.chats.reply_title'))}</span></label>"
        '<div class="row-control"><textarea name="text" id="reply-text" rows="4" '
        f'placeholder="{_esc(ctx.tr("inbox.chats.reply_placeholder"))}"></textarea></div></div>'
        '<div class="row"><div class="row-control"><button type="submit" class="btn">'
        f"{_esc(ctx.tr('inbox.chats.reply_submit'))}</button></div></div></form>"
    )
    parts.append("</fieldset>")
    return "".join(parts)


# --- 待核对页（unknown 发件记录 + 人工补记入口） ---


def _operation_card(ctx: I18nContext, platform_id: str, account_id: str, operation: BusinessOperationRecord) -> str:
    composite = operation.session_key
    detail = chat_session_url(platform_id, account_id, composite)
    upstream = (
        f" · upstream_message_id=<code>{_esc(operation.upstream_message_id)}</code>"
        if operation.upstream_message_id
        else ""
    )
    return (
        f'<div class="mcp-card"><div class="mcp-card-head">'
        f'<a href="{_esc(detail)}"><b><code>{_esc(composite)}</code></b></a>'
        '<span class="badge warn">unknown</span></div>'
        f'<div class="mcp-card-meta">{_format_time(ctx, operation.updated_at)}'
        f" · operation_key=<code>{_esc(operation.operation_key)}</code>"
        f" · {_esc(ctx.tr('inbox.chats.reply_target', target=operation.target or '-'))}"
        f" · draft_version={int(operation.draft_version)}{upstream}</div>"
        f'<div class="mcp-card-meta">{_esc(operation.detail)}</div>'
        # 人工补记：凭远端证据（上游消息 ID）补记为已送达；失败补记不需要证据
        f'<form method="post" action="{_esc(_pending_url(platform_id, account_id))}'
        f'/{_esc(quote(operation.operation_key, safe=""))}/confirm" class="inline-form">'
        f'<label class="row-info" for="confirm-{_esc(operation.operation_key)}">'
        f'<span class="row-title">{_esc(ctx.tr("inbox.chats.confirm_label"))}</span></label>'
        f'<input type="text" name="upstream_message_id" id="confirm-{_esc(operation.operation_key)}"'
        ' placeholder="1000001" required>'
        f'<button type="submit" class="btn small">{_esc(ctx.tr("inbox.chats.confirm_button"))}</button></form>'
        f'<form method="post" action="{_esc(_pending_url(platform_id, account_id))}'
        f'/{_esc(quote(operation.operation_key, safe=""))}/mark-failed" class="inline-form">'
        f'<button type="submit" class="btn small danger">{_esc(ctx.tr("inbox.chats.mark_failed_button"))}</button></form>'
        "</div>"
    )


def render_chats_pending(
    account: AccountRecord,
    platform: PlatformRecord,
    operations: Sequence[BusinessOperationRecord],
    *,
    msg: str = "",
    msg_ok: bool = True,
    next_cursor: Optional[tuple[float, str]] = None,
) -> str:
    """待核对页正文：``outbox.list_pending(account_id)`` 的 unknown 记录 + 补记表单。"""
    ctx = _ctx()
    back = chats_base_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>{_esc(ctx.tr("inbox.chats.pending_legend", account=account.display_name))}</legend>',
        f'<div class="hint">{_esc(ctx.tr("inbox.chats.pending_hint"))}</div>',
        f'<div class="actions-row"><a class="btn small" href="{_esc(back)}">'
        f"{_esc(ctx.tr('inbox.chats.back_list'))}</a></div>",
    ]
    if msg:
        css = " ok" if msg_ok else " err"
        parts.append(f'<div class="msg{css}">{_esc(msg)}</div>')
    if not operations:
        parts.append(_empty_hint(ctx.tr("inbox.chats.pending_empty")))
    for operation in operations:
        parts.append(_operation_card(ctx, platform.platform_id, account.account_id, operation))
    if next_cursor is not None:
        parts.append(_next_page_link(ctx, _pending_url(platform.platform_id, account.account_id), next_cursor))
    parts.append("</fieldset>")
    return "".join(parts)


# --- 未装配（业务收件流未注入 WebUI）的诚实空态 ---


def render_chats_not_wired(account: AccountRecord, platform: PlatformRecord) -> str:
    ctx = _ctx()
    return (
        f'<fieldset class="group"><legend>{_esc(ctx.tr("inbox.chats.legend", account=account.display_name))}</legend>'
        f'<div class="hint">{_esc(ctx.tr("inbox.chats.not_wired"))}</div></fieldset>'
    )


# --- 路由层用的会话键校验（SessionKey.from_composite 的页面侧包装） ---


def parse_session_segment(segment: str, account: AccountRecord) -> SessionKey:
    """URL 路径段 → SessionKey：格式非法或归属其他账号时抛 ValueError。

    账号归属（§二.1）：composite 的 account_id 段必须等于当前账号——
    A 账号的会话 URL 换 B 账号 ID 时，路由先经 ``_resolve_account`` 404，
    composite 段再核对一次，两层防护都不静默放行。
    """
    key = SessionKey.from_composite(segment)
    if key.account_id != account.account_id:
        raise ValueError("session belongs to another account")
    return key
