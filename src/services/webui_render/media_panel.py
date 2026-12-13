"""Account media library page: register, share and revoke across platforms.

No JavaScript and no new CSS: the page is a form + table built from the same
panel.css classes as every other workspace page. Uploads are read into memory
with an explicit size cap, hashed, and registered as a reference; nothing is
copied between platforms.
"""

from __future__ import annotations

import html as _html

from .graphics import icon as svg_icon
from .platform_pages import account_page_url

MEDIA_PAGE = "media"

#: Hard cap for one upload. aiohttp rejects bodies over 1 MB by default, so the
#: page keeps a margin and refuses bigger files with an explicit message.
MAX_UPLOAD = 900 * 1024


def esc(value):
    return _html.escape(str(value if value is not None else ""), quote=True)


def url(platform_id, account_id):
    return account_page_url(platform_id, account_id, MEDIA_PAGE)


def _group(title, icon_name, body):
    return (f'<fieldset class="group"><legend>{svg_icon(icon_name, "nav-icon")}'
            f"{esc(title)}</legend>{body}</fieldset>")


def _empty(icon_name, text):
    return f'<div class="empty-state">{svg_icon(icon_name, "empty-icon")}<p>{esc(text)}</p></div>'


def _size(value: int) -> str:
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value} B"


def render_library(items, *, notice="", errored=False):
    """The assets this account can use, with origin attribution.

    手机优先：两列（素材 / 来源），级别做成徽章放进第一列，长 ID 截断——
    窄屏上四列会把表头挤成逐字换行。
    """
    if not items:
        return _empty("files", "还没有素材。上传一张图片或一个文件后会出现在这里。")
    rows = []
    for item in items:
        badge = ('<span class="badge warn">私密</span>' if item.get("private")
                 else '<span class="badge">普通</span>')
        name = str(item.get("name") or item.get("aid") or "")
        aid = str(item.get("aid") or "")
        short_aid = aid[:8] + "…" if len(aid) > 9 else aid
        origin = str(item.get("origin_account") or "")
        short_origin = origin.split(":")[-1]
        short_origin = short_origin[:9] + "…" if len(short_origin) > 10 else short_origin
        rows.append([
            f'<b>{esc(name)}</b>{badge}'
            f'<div class="hint">{esc(item.get("kind"))} · {esc(short_aid)}</div>',
            f'{esc(item.get("origin_platform"))}'
            f'<div class="hint">{esc(short_origin)}</div>',
        ])
    head = "".join(f'<th scope="col">{esc(h)}</th>' for h in ("素材", "来源"))
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    note = ""
    if notice:
        cls = "badge err" if errored else "badge ok"
        note = f'<p><span class="{cls}">{esc(notice)}</span></p>'
    return (note + '<div class="table-wrap" tabindex="0" role="region">'
            f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
            '<p class="hint">共享只创建引用：素材仍留在来源账号，删除来源会同时失效。</p>')


def render_upload(platform_id, account_id, notice=""):
    action = url(platform_id, account_id)
    return (
        f'<form method="post" action="{esc(action)}" enctype="multipart/form-data">'
        '<input type="hidden" name="action" value="register">'
        '<div class="row"><label class="row-info" for="media-file">'
        '<span class="row-title">选择文件</span><span class="row-key">file</span></label>'
        '<div class="row-control"><input type="file" id="media-file" name="file" required>'
        f'<span class="hint">单个文件上限 {_size(MAX_UPLOAD)}；按内容哈希登记，重复上传不会产生副本。</span>'
        "</div></div>"
        '<div class="row"><label class="row-info" for="media-name">'
        '<span class="row-title">显示名</span><span class="row-key">name</span></label>'
        '<div class="row-control"><input type="text" id="media-name" name="name" '
        'maxlength="200" placeholder="留空则用文件名"></div></div>'
        '<div class="row"><label class="row-info" for="media-private">'
        '<span class="row-title">私密素材</span><span class="row-key">private</span></label>'
        '<div class="row-control"><input type="checkbox" id="media-private" name="private" value="yes">'
        '<span class="hint">私密素材只能在本账号的私聊里使用，不能跨账号或发到群里。</span></div></div>'
        '<div class="row"><div class="row-control"><button type="submit" class="btn">登记素材</button>'
        + (f'<span class="hint">{esc(notice)}</span>' if notice else "") +
        "</div></div></form>"
    )


def render_share_form(platform_id, account_id, items):
    """Sharing a reference needs an explicit asset id: no implicit "latest"."""
    if not items:
        return _empty("files", "先登记一个素材，再把它共享到其他会话。")
    options = "".join(
        f'<option value="{esc(item.get("aid"))}">{esc(item.get("name") or item.get("aid"))}'
        f'（{esc(item.get("origin_platform"))}）</option>'
        for item in items
    )
    action = url(platform_id, account_id)
    return (
        f'<form method="post" action="{esc(action)}">'
        '<input type="hidden" name="action" value="share">'
        '<div class="row"><label class="row-info" for="media-aid">'
        '<span class="row-title">素材</span><span class="row-key">aid</span></label>'
        f'<div class="row-control"><select id="media-aid" name="aid" required>{options}</select></div></div>'
        '<div class="row"><label class="row-info" for="media-room">'
        '<span class="row-title">目标会话</span><span class="row-key">room</span></label>'
        '<div class="row-control"><input type="text" id="media-room" name="room" '
        'maxlength="120" placeholder="群号 / 用户号 / 频道"><span class="hint">'
        "会话内可见；私密素材必须勾选下面的私聊选项。</span></div></div>"
        '<div class="row"><label class="row-info" for="media-private-room">'
        '<span class="row-title">目标是私聊</span><span class="row-key">private_room</span></label>'
        '<div class="row-control"><input type="checkbox" id="media-private-room" '
        'name="private_room" value="yes"><span class="hint">私密素材只能共享到本账号的私聊。</span>'
        "</div></div>"
        '<div class="row"><div class="row-control"><button type="submit" class="btn">共享</button>'
        "</div></div></form>"
    )


def render_revoke_form(platform_id, account_id, items):
    if not items:
        return ""
    options = "".join(
        f'<option value="{esc(item.get("aid"))}">{esc(item.get("name") or item.get("aid"))}</option>'
        for item in items
    )
    action = url(platform_id, account_id)
    return (
        f'<form method="post" action="{esc(action)}">'
        '<input type="hidden" name="action" value="revoke">'
        '<div class="row"><label class="row-info" for="media-revoke-aid">'
        '<span class="row-title">撤销共享</span><span class="row-key">aid</span></label>'
        f'<div class="row-control"><select id="media-revoke-aid" name="aid" required>{options}</select>'
        '<input type="text" name="room" maxlength="120" placeholder="目标会话" required>'
        '<button type="submit" class="btn danger">撤销</button></div></div></form>'
    )


def render_media(platform_id, account_id, *, items=(), notice="", errored=False):
    body = _group("媒体库", "files", render_library(items, notice=notice, errored=errored))
    body += _group("登记素材", "add", render_upload(platform_id, account_id))
    body += _group("共享到会话", "external", render_share_form(platform_id, account_id, items))
    revoke = render_revoke_form(platform_id, account_id, items)
    if revoke:
        body += _group("撤销共享", "lock", revoke)
    return body


def render_not_wired():
    return _group("这一页还读不到数据", "warning",
                  _empty("warning", "后台没把账号数据接上，所以素材库是空的。接上之后会自动出现。"))


__all__ = [
    "MAX_UPLOAD",
    "MEDIA_PAGE",
    "render_media",
    "render_not_wired",
    "url",
]
