"""Server-rendered, per-account workflow desk. All mutations use signed revision forms."""

import asyncio
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime
from html import escape as esc

from src.business.desk import PAGE_SIZE
from src.services.i18n import DEFAULT_LOCALE, build_context, current

from .platform_pages import account_page_url

_SECRET = secrets.token_bytes(32)
_FLAGS = ("MEMORY_ENABLED", "AI_MEMORY_ENABLED", "PRIVATE_CHAT_MEMORY_ENABLED")
VIEWS = ("agenda", "cases", "memory", "activity", "drafts")


class FormError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def tr(key):
    return (current() or build_context(locale=DEFAULT_LOCALE)).tr("desk." + key)


def stamp(ts):
    ctx = current() or build_context(locale=DEFAULT_LOCALE)
    return esc(ctx.format_datetime(datetime.fromtimestamp(ts, UTC), seconds=True))


def badge(key):
    style = (
        "ok"
        if key in {"handled", "accepted", "published", "answered", "closed", "on", "active"}
        else (
            "warn"
            if key in {"pending", "review", "unknown", "draft", "invalid", "denied", "missed"}
            else ("err" if key in {"error", "failed"} else "")
        )
    )
    return f'<span class="badge {style}">{tr(key)}</span>'


def metric(key, value):
    return (
        f'<div class="mcp-card workspace-metric"><span class="hint">{tr(key)}</span><strong>{int(value)}</strong></div>'
    )


def sign(request, desk, fields):
    auth = request.headers.get("Authorization", "")
    session = (auth[7:] if auth.startswith("Bearer ") else "") or request.cookies.get("fb_token", "")
    raw = json.dumps(
        [session, request.path, request.query.get("view", "agenda"), desk.lane, desk.account, fields], sort_keys=True
    ).encode()
    return hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()


def form(request, desk, action, item=None, *, flags=None):
    fields = {"action": action}
    if item:
        fields.update(room=item.room.key(), uid=item.uid, version=str(item.version))
    if flags is not None:
        fields["before"] = flags
    fields["proof"] = sign(request, desk, fields)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{esc(v)}">' for k, v in fields.items())
    return f'<form method="post" class="desk-form">{hidden}'


def action_form(request, desk, action, item):
    parts = [form(request, desk, action, item)]
    if action in {"answer", "close", "revise"}:
        parts.append(
            f'<input name="detail" required maxlength="200" placeholder="{tr(action)}" aria-label="{tr(action)}">'
        )
    if action in {"publish", "withdraw", "cancel"}:
        parts.append(f'<label><input type="checkbox" name="confirm" required value="yes"> {tr("confirm")}</label>')
    css = "small" if action in {"cancel", "withdraw"} else ""
    parts.append(f'<button class="btn {css}" type="submit">{tr(action)}</button></form>')
    return "".join(parts)


def flags(config):
    return "".join("1" if getattr(config, key, False) else "0" for key in _FLAGS)


def update_flags(service, before, values):
    with service._write_lock:
        if flags(service.config) != before:
            raise ValueError
        return service.update_many(values)


async def submit(request, server, desk, view):
    flow = server.workflows
    data = await request.post()
    action = data.get("action", "")
    keys = ("action", "before") if action == "save" else ("action", "room", "uid", "version")
    fields = {k: data.get(k, "") for k in keys}
    proof = data.get("proof", "")
    if (
        not all(isinstance(x, str) for x in [*fields.values(), proof])
        or not proof.isascii()
        or not hmac.compare_digest(proof, sign(request, desk, fields))
    ):
        raise FormError(403, tr("invalid_form"))
    if action in {"publish", "cancel", "withdraw"} and data.get("confirm") != "yes":
        raise FormError(400, tr("confirm"))
    try:
        if action == "save" and view == "memory" and desk.lane == "default":
            values = {k: data.get(k) for k in _FLAGS}
            if not all(v in ("true", "false") for v in values.values()):
                raise ValueError
            ok, message = await asyncio.to_thread(update_flags, server.config_service, fields["before"], values)
            if not ok:
                raise ValueError
            return "sync" if "。" in message else "saved"
        if action in {"publish", "cancel"} and view == "drafts" and desk.lane == "default":
            poster = getattr(flow.router, "_qzone_poster", None)
            editor = flow.editorial
            if not poster or not poster.review or editor.room.key() != fields["room"] or not flow.legacy_active:
                raise ValueError
            item = await asyncio.to_thread(flow.store.get, editor.room, fields["uid"], int(flow.clock()))
            if not item or str(item.version) != fields["version"] or item.kind != "post" or item.state != "draft":
                raise ValueError
            if action == "cancel":
                if not await editor.cancel(item):
                    raise ValueError
                return "saved"
            if not (flow.config.AI_QZONE_ENABLED and flow.config.AI_QZONE_AUTO_ENABLED):
                raise ValueError
            try:
                result = await editor.publish(item, poster.publish_payload)
            except Exception:
                return "uncertain"
            return "published" if isinstance(result, dict) and result.get("ok") and result.get("tid") else "uncertain"
        if view in {"agenda", "cases"} and action in {"answer", "revise", "withdraw", "review", "close"}:
            await asyncio.to_thread(
                desk.apply,
                flow,
                fields["room"],
                fields["uid"],
                int(fields["version"]),
                action,
                str(data.get("detail", "")).strip(),
            )
            return "saved"
        raise ValueError
    except ValueError:
        raise FormError(409, tr("conflict")) from None


async def memory(request, flow, desk):
    result = await asyncio.to_thread(desk.memory, flow.store)
    out = [
        f'<fieldset class="group"><legend>{tr("versions")}</legend><p class="hint">{tr("privacy")}</p>',
        '<div class="workspace-grid">',
    ]
    for origin in ("group", "private"):
        new, old = [result.get((origin, s), (0, 0)) for s in ("current", "expired")]
        last = max(new[1], old[1])
        out.append(
            f'<div class="mcp-card"><b>{tr(origin)}</b><div class="desk-line">'
            f"<span>{tr('current')} <strong>{new[0]}</strong></span><span>{tr('expired')} <strong>{old[0]}</strong></span></div>"
            f'<div class="hint">{tr("latest")} {stamp(last) if last else "—"}</div></div>'
        )
    out.append(f'</div></fieldset><fieldset class="group"><legend>{tr("global")}</legend>')
    editable = desk.lane == "default"
    before = flags(flow.config)
    if editable:
        out.append(form(request, desk, "save", flags=before))
    for key, value in zip(_FLAGS, before, strict=True):
        out.append(f'<label class="desk-row"><span>{tr(key)}<small>{key}</small></span>')
        if editable:
            out.append(f'<select name="{key}">')
            for setting, label in (("true", "on"), ("false", "off")):
                selected = " selected" if (value == "1") == (setting == "true") else ""
                out.append(f'<option value="{setting}"{selected}>{tr(label)}</option>')
            out.append("</select>")
        else:
            out.append(badge("on" if value == "1" else "off"))
        out.append("</label>")
    if editable:
        out.append(f'<button class="btn">{tr("save")}</button></form>')
    else:
        out.append(f'<a class="btn small" href="/panel/workflows?view=memory">{tr("global")}</a>')
    return "".join(out) + "</fieldset>"


async def records(request, flow, desk, view, page, active):
    rows, more = await asyncio.to_thread(desk.records, flow.store, int(flow.clock()), view, page, active)
    out = []
    if view == "agenda":
        counts = await asyncio.to_thread(desk.counts, flow.store, int(flow.clock()))
        out.append(
            '<div class="workspace-metrics">'
            + "".join(metric(k, counts.get(("task", k), 0)) for k in ("open", "unknown", "missed", "failed"))
            + "</div>"
        )
    mode = "all" if active else "active_only"
    out.append(
        f'<fieldset class="group"><legend>{tr(view)}</legend><div class="desk-line">'
        f'<span class="hint">{tr("group_only")}</span><a href="?view={view}&amp;all={int(active)}">{tr(mode)}</a></div>'
    )
    for item, history in rows:
        key = item.room.session
        name = key.external_id + (" · " + key.scope_extra if key.scope_extra else "")
        out.append(
            f'<article class="mcp-card"><div class="mcp-card-head">{badge(item.state)}'
            f"<b>{tr(item.kind)}</b> · {esc(name)}</div>"
        )
        if item.kind == "case":
            out.append(f"<p>{tr('signal' if 'text' not in item.data else 'report')}</p>")
        for field in ("text", "answer", "appeal", "resolution"):
            if item.data.get(field):
                out.append(f'<p class="desk-copy">{esc(str(item.data[field]))}</p>')
        out.append(
            f"<details><summary>{tr('history')} · v{item.version} · {stamp(item.changed)}</summary>"
            f"<code>{esc(item.uid)}</code>"
        )
        for ver, changed, _, _, state in reversed(history):
            out.append(f'<div class="desk-line">v{ver} {badge(state)} <time>{stamp(changed)}</time></div>')
        out.append("</details>")
        for op in desk.operations(flow, item):
            out.append(action_form(request, desk, op, item))
        out.append("</article>")
    if not rows:
        out.append(f'<p class="hint">{tr("empty")}</p>')
    return "".join(out) + "</fieldset>", more


async def drafts(request, flow, desk, page):
    poster = getattr(flow.router, "_qzone_poster", None)
    review = bool(flow.legacy_active and poster and poster.review)
    rows, more = await asyncio.to_thread(desk.drafts, flow, page)
    out = [
        f'<fieldset class="group"><legend>{tr("drafts")}</legend>',
        f'<p class="hint">{tr("review_on" if review else "review_off")}</p>',
    ]
    for item in rows:
        out.append(
            f'<article class="mcp-card">{badge(item.state)} <time>{stamp(item.changed)}</time>'
            f'<p class="desk-copy">{esc(item.data["content"])}</p>'
        )
        if images := item.data.get("images"):
            out.append(f'<div class="hint">{tr("images")} {esc(", ".join(images))}</div>')
        if review and item.state == "draft":
            if flow.config.AI_QZONE_ENABLED and flow.config.AI_QZONE_AUTO_ENABLED:
                out.append(action_form(request, desk, "publish", item))
            out.append(action_form(request, desk, "cancel", item))
        out.append("</article>")
    if not rows:
        out.append(f'<p class="hint">{tr("empty")}</p>')
    return "".join(out) + "</fieldset>", more


def activity(flow, desk, page):
    events = list(desk.traces(tuple(flow.diagnostics)))
    out = [f'<fieldset class="group"><legend>{tr("activity")}</legend><p class="hint">{tr("log_hint")}</p>']
    visible = events[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    for at, origin, action, result in visible:
        out.append(
            f'<div class="desk-row"><span>{tr(origin)} · {tr(action)}'
            f"<small>{stamp(at)}</small></span>{badge(result)}</div>"
        )
    if not visible:
        out.append(f'<p class="hint">{tr("empty")}</p>')
    return "".join(out) + "</fieldset>", len(events) > (page + 1) * PAGE_SIZE


async def render_desk(request, flow, desk, services, views, view, page, active, url):
    account = desk.lane == "multi"
    out = [
        '<div class="desk"><details class="desk-switch"><summary>' + tr("switch") + "</summary>",
        '<div class="actions-row"><a class="btn small" href="/panel/workflows">' + tr("default") + "</a>",
    ]
    for other in services.account_repo.list():
        link = account_page_url(other.platform_id, other.account_id, "workflows")
        out.append(
            f'<a class="btn small" href="{esc(link)}">{esc(other.platform_id)} · {esc(other.display_name)} · {esc(other.account_id)}</a>'
        )
    out.append('</div></details><nav class="desk-tabs">')
    for tab in views:
        attr = ' aria-current="page"' if tab == view else ""
        out.append(f'<a href="?view={tab}"{attr}>{tr(tab)}</a>')
    out.append("</nav>")
    if account or not flow.legacy_active:
        out.append(f'<p class="hint">{tr("readonly")}</p>')
    if view == "memory":
        body, more = await memory(request, flow, desk), False
    elif view == "activity":
        body, more = activity(flow, desk, page)
    elif view == "drafts":
        body, more = await drafts(request, flow, desk, page)
    else:
        body, more = await records(request, flow, desk, view, page, active)
    out.append(body)
    if page or more:
        out.append('<div class="actions-row">')
        if page:
            out.append(f'<a class="btn small" href="{esc(url(page - 1))}">{tr("prev")}</a>')
        if more:
            out.append(f'<a class="btn small" href="{esc(url(page + 1))}">{tr("next")}</a>')
        out.append("</div>")
    return "".join(out) + "</div>"
