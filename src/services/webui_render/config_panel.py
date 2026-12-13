"""webui_render 配置页：分组表单 + MCP 卡片编辑器（零 JS）。"""

from src.config import FILE_PARSE_FORMAT_NAMES
from src.services.webui_render.category_constants import CATEGORY_GROUPS
from src.services.webui_render.category_constants import (  # 单源
    CATEGORY_LABELS as _DEFAULT_LABELS,
)
from src.services.webui_render.category_constants import (
    CATEGORY_ORDER as _DEFAULT_ORDER,
)
from src.services.webui_render.graphics import icon
from src.services.webui_render.i18n_runtime import request_tr
from src.services.webui_render.util import _esc
from src.utils.message_analysis_config import ANALYSIS_API_KEYS

# ---------- 花语记忆：模型配置链状态徽标（零 JS；未配置/缺配置/已配置） ----------
_BLOSSOM_MODEL_KEYS = {
    "BLOSSOM_MEMORY_EMBEDDING_MODEL": ("BLOSSOM_MEMORY_EMBEDDING_ENABLED",
                                       "BLOSSOM_MEMORY_EMBEDDING_API_URL"),
    "BLOSSOM_MEMORY_RERANKER_MODEL": ("BLOSSOM_MEMORY_RERANKER_ENABLED",
                                      "BLOSSOM_MEMORY_RERANKER_API_URL"),
}


def _blossom_model_status_badge(cfgs, c: dict) -> str:
    """模型/API 配置行的链状态：未启用 / 缺模型或地址 / 已配置。"""
    key = c["key"]
    if key not in _BLOSSOM_MODEL_KEYS:
        return ""
    sub_switch, url_key = _BLOSSOM_MODEL_KEYS[key]
    cur = {x["key"]: str(x.get("current") or "") for x in cfgs}
    enabled = cur.get(sub_switch, "false").lower() in ("true", "1")
    if not enabled:
        return '<span class="badge">未启用</span>'
    model_ok = bool(cur.get(key, "").strip())
    url_ok = bool(cur.get(url_key, "").strip())
    if model_ok and url_ok:
        return '<span class="badge ok">已配置</span>'
    return '<span class="badge warn">缺模型或地址</span>'


def render_config_sections(configs, active_cat: str = "all", mcp_edit=None, mcp_test_status=None, mcp_tool_counts=None,
                           category_order=None, category_labels=None, *, show_nav=True) -> str:
    """Render the settings directory, advanced directory, or selected form."""
    order = category_order if category_order is not None else _DEFAULT_ORDER
    labels = category_labels if category_labels is not None else _DEFAULT_LABELS
    # 归一化：空分类等价于「全部」。否则 cat=""（面板默认入口）会被下面的
    # `active_cat not in cats` 判定为未知分类并退回索引页 —— 打开面板看不到任何配置项。
    active_cat = (active_cat or "all").strip() or "all"
    by_cat: dict = {}
    for c in configs:
        by_cat.setdefault(c["category"], []).append(c)
    cats = [cat for cat in order if by_cat.get(cat)]
    if show_nav:
        cats = [cat for cat in cats if cat != "FileParse"]
        if active_cat == "advanced":
            return _render_advanced_index(cats, labels)
        if active_cat != "all" and active_cat not in cats:
            return _render_settings_index(cats, labels)
    nav = _render_settings_back(active_cat) if show_nav else ""
    shown_cats = cats if active_cat == "all" else [active_cat] if active_cat in cats else []
    sections = []
    for cat in shown_cats:
        label = labels.get(cat, cat)
        action = f"/panel/save?cat={_esc(cat)}"
        mcp_raw = None
        rows_html = []
        blossom_on = _blossom_on(by_cat[cat])
        for c in by_cat[cat]:
            if c["key"] == "MCP_SERVERS":
                mcp_raw = c.get("current", "")  # MCP_SERVERS 单独渲染为表单编辑器
                continue
            # 高级记忆层级门控（零 JS）：总开关 OFF → 除总开关本身外一律不渲染
            # （子开关、模型/API、密钥、参数一并不显示）；总开关 ON → 全部渲染；
            # 子开关 OFF → 该子开关的专属配置不渲染（_BLOSSOM_SUB_CONFIG_KEYS）。
            if _is_blossom_key(c["key"]) and not blossom_on and c["key"] != _BLOSSOM_MASTER_KEY:
                continue
            if c["key"] in _BLOSSOM_SUB_CONFIG_KEYS and not _blossom_sub_switch_on(by_cat[cat], c["key"]):
                continue
            extra = _blossom_model_status_badge(by_cat[cat], c)
            rows_html.append(_render_config_row(c, extra_badges=extra))
        if cat == "BlossomMemory" and not blossom_on:
            rows_html.append('<div class="hint">总开关为 OFF：开启并保存后，这里会显示模型、密钥与参数配置。</div>')

        editor = ""
        if mcp_raw is not None:
            defaults = {c["key"]: c.get("current") for c in by_cat[cat]}
            editor = render_mcp_editor(
                mcp_raw, edit_index=mcp_edit, mcp_test_status=mcp_test_status,
                mcp_tool_counts=mcp_tool_counts, default_tools=defaults.get("MCP_ALLOWED_TOOLS") or "",
                default_timeout=defaults.get("MCP_TIMEOUT") or 15,
            )
        body = (
            f'<form method="post" action="{action}">{"".join(rows_html)}'
            '<div class="group-actions"><button type="submit" class="btn">保存本组</button></div>'
            '</form>'
            + editor
        )
        # 折叠（<details>/<summary> 原生，零 JS）+ 开关状态徽标。
        # 全部默认展开（open）——配置开箱即见；用户可手动收起单个分组（details 原生）。
        # 花语记忆总开关 OFF 时，除总开关本身外全部由上方门控不渲染（含模型/密钥/参数）。
        summary_status = _cat_status_badge(by_cat[cat])
        section = (
            f'<details class="cfg-group" open>'
            f'<summary class="cfg-summary"><span class="cfg-caret" aria-hidden="true"></span>'
            f'{_esc(label)}{summary_status}</summary>'
            + body
            + '</details>'
        )
        sections.append(section)
    return nav + "\n" + "\n".join(sections)


# 总开关键 + 花语记忆键前缀（总开关 OFF 时整组只留总开关）
_BLOSSOM_MASTER_KEY = "BLOSSOM_MEMORY_ENABLED"
_BLOSSOM_PREFIX = "BLOSSOM_MEMORY_"


def _is_blossom_key(key) -> bool:
    """是否属于花语记忆分类的键（前缀判定；与分类常量解耦，便于单测）。"""
    return str(key or "").startswith(_BLOSSOM_PREFIX)


# 子开关（总开关 ON 时渲染）
_BLOSSOM_SUB_SWITCH_KEYS = {
    "BLOSSOM_MEMORY_EMBEDDING_ENABLED", "BLOSSOM_MEMORY_RERANKER_ENABLED",
    "BLOSSOM_MEMORY_EXTRACT_ENABLED", "BLOSSOM_MEMORY_RETRIEVAL_ENABLED",
}
# 子开关 → 其专属配置键（子开关 OFF 时不渲染）
# 模型/API 配置：始终渲染（用户需先看见模型才能启用功能——不随子开关隐藏）
_BLOSSOM_SUB_CONFIG_KEYS = {}
# 总开关配置键（始终渲染）
_BLOSSOM_ADVANCED_KEYS = frozenset()


def _blossom_on(cfgs) -> bool:
    """高级记忆总开关（渲染门控）。"""
    for c in cfgs:
        if c["key"] == "BLOSSOM_MEMORY_ENABLED":
            return str(c.get("current") or "").lower() in ("true", "1")
    return False


def _blossom_sub_switch_on(cfgs, config_key: str) -> bool:
    """子开关状态（渲染门控）：未列出归属的键仅受总开关控制。"""
    sw = _BLOSSOM_SUB_CONFIG_KEYS.get(config_key)
    if sw is None:
        return True
    for c in cfgs:
        if c["key"] == sw:
            return str(c.get("current") or "").lower() in ("true", "1")
    return False


def _cat_status_badge(cfgs) -> str:
    """分类内 *_ENABLED 开关徽标（ON/OFF；无开关分类无徽标）。"""
    badges = []
    for c in cfgs:
        if c["key"].endswith("_ENABLED") and c.get("type") == "bool":
            on = str(c.get("current") or "").lower() in ("true", "1")
            names = {"FILE_PARSE_ENABLED": "解析总开关", "FILE_PARSE_GROUP_UPLOAD_ENABLED": "群文件自动解析"}
            label = names.get(c["key"], c["key"].replace("_", " ").lower())
            badges.append(f'<span class="badge{" warn" if not on else ""}">{_esc(label)} {"ON" if on else "OFF"}</span>')
    return f'<span class="badges">{"".join(badges)}</span>' if badges else ""

#: MCP 认证方式（value → 中文标签）。OAuth 未实现，故不列出。
_MCP_AUTH_OPTIONS = (
    ("none", "无认证"),
    ("bearer", "Bearer Token"),
    ("api_key", "API Key（自定义 header 名）"),
    ("header", "自定义 Header"),
    ("basic", "Basic Auth"),
)


def _mcp_auth_options_html(current: str) -> str:
    return "".join(
        '<option value="%s"%s>%s</option>' % (v, " selected" if v == current else "", _esc(label))
        for v, label in _MCP_AUTH_OPTIONS)


def _mcp_auth_label(spec) -> str:
    """卡片上的认证摘要：只显示类型与是否已配置，绝不含密钥。"""
    kind = str((spec or {}).get("type") or "none")
    if kind == "none":
        return "无认证"
    return "%s（已配置）" % kind


def render_mcp_editor(raw: str, default_timeout: int = 15, edit_index=None, mcp_test_status=None,
                      mcp_tool_counts=None, default_tools: str = "") -> str:
    """把 MCP_SERVERS 的 JSON 渲染成卡片式列表（每个 server 一张卡，零 JS）。

    默认显示摘要卡 + 按钮（启用/停用、测试、编辑、删除）；点"编辑"（?cat=MCP&edit=i）
    时该 server 渲染为编辑表单。添加服务器表单始终在底部。
    """
    import json
    servers = []
    raw = (raw or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                servers = [x for x in data if isinstance(x, dict)]
        except json.JSONDecodeError:
            servers = []
    blocks = []
    for i, s in enumerate(servers):
        if s.get("allowed_tools") is None:
            s["allowed_tools"] = s.get("tools") if s.get("tools") is not None else default_tools
        if s.get("timeout") is None:
            s["timeout"] = default_timeout
        if edit_index is not None and i == edit_index:
            blocks.append(_mcp_server_form(i, s, "编辑", default_timeout))
        else:
            blocks.append(_mcp_server_card(i, s, (mcp_test_status or {}).get(s.get("name")), tool_count=(mcp_tool_counts or {}).get(s.get("name"))))
    blocks.append(_mcp_server_form(None, {}, "添加", default_timeout))
    return '<div class="mcp-editor">' + "".join(blocks) + "</div>"

def _mcp_server_card(i, s, test_status=None, tool_count=None) -> str:
    """服务器摘要卡 + 操作按钮（启用/停用、测试、编辑、删除）。"""
    name = _esc(s.get("name", ""))
    url = str(s.get("url") or "")
    # 工具数量：优先运行时已同步数；无则用配置白名单数；留空=放行所有
    tools_allow = str(s.get("allowed_tools", "") or "").strip()
    if tool_count is not None:
        tools_label = f"{tool_count} 个工具"
    elif tools_allow:
        tools_label = f"{len([t for t in tools_allow.split(',') if t.strip()])} 个工具"
    else:
        tools_label = "全部工具"
    transport = "sse" if url.lower().startswith("sse://") or "/sse" in url.lower() else "streamable-http"
    enabled = bool(s.get("enabled", True))
    status = '<span class="badge">已启用</span>' if enabled else '<span class="badge warn">已停用</span>'
    toggle = "停用" if enabled else "启用"
    target = (f'<input type="hidden" name="mcp_index" value="{i}">'
              f'<input type="hidden" name="mcp_original_name" value="{name}">')
    return (
        '<div class="mcp-card">'
        f'<div class="mcp-card-head"><b>{name}</b>{status}</div>'
        f'<div class="mcp-card-meta">{_esc(transport)} · {_esc(tools_label)} · 认证：{_esc(_mcp_auth_label(s.get("auth")))}</div>'
        f'<div class="mcp-card-url">{_esc(url)}</div>'
        + (_mcp_test_status_html(test_status) if test_status else "")
        + '<div class="actions-row">'
        # 每个操作是独立、紧凑的按钮（toggle 与 test 不再塞进同一个 form），窄屏也横向不竖排
        + '<form method="post" action="/panel/mcp/edit" class="inline-form">'
        + target
        + f'<button type="submit" name="mcp_action" value="toggle" class="btn small">{toggle}</button>'
        + '</form>'
        + '<form method="post" action="/panel/mcp/edit" class="inline-form">'
        + target
        + '<button type="submit" name="mcp_action" value="test" class="btn small">测试</button>'
        + '</form>'
        + f'<a class="btn small" href="/panel?cat=MCP&edit={i}">编辑</a>'
        + '<form method="post" action="/panel/mcp/edit" class="inline-form">'
        + target
        + '<button type="submit" name="mcp_action" value="delete" class="btn small danger">删除</button>'
        + '</form>'
        + '</div></div>'
    )

def _mcp_test_status_html(test_status) -> str:
    ok, msg = test_status
    cls = "ok" if ok else "err"
    label = request_tr("shell.message.ok", "成功") if ok else request_tr("shell.message.err", "错误")
    mark = icon("ok" if ok else "error", "inline-icon", label=label)
    return f'<div class="mcp-card-test {cls}">{mark} {_esc(msg)}</div>'

def _mcp_server_form(index, s, title, default_timeout: int = 15) -> str:
    idx = "" if index is None else str(index)
    prefix = f"mcp-{idx or 'new'}"
    name = _esc(s.get("name", ""))
    url = _esc(s.get("url", ""))
    tools = _esc(s.get("allowed_tools", ""))
    timeout = _esc(s.get("timeout", default_timeout))
    checked = " checked" if s.get("enabled", True) else ""
    # 认证字段：secret（token / password）一律不回显，只给占位提示
    auth = s.get("auth") if isinstance(s.get("auth"), dict) else {}
    auth_type = str(auth.get("type") or "none")
    auth_header_val = _esc(auth.get("header") or auth.get("name") or "")
    auth_user_val = _esc(auth.get("username") or "")
    token_ph = ("********（留空保持原值）" if str(auth.get("token") or auth.get("value") or "").strip()
                else "粘贴 token")
    pwd_ph = ("********（留空保持原值）" if str(auth.get("password") or "").strip() else "basic 密码")
    auth_rows = (
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_type"><span class="row-title">认证方式</span>'
        '<span class="row-key">auth.type</span></label>'
        f'<div class="row-control"><select name="mcp_auth_type" id="{prefix}-mcp_auth_type">{_mcp_auth_options_html(auth_type)}</select></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_token"><span class="row-title">Token / 值</span>'
        '<span class="row-key">auth.token</span></label>'
        f'<div class="row-control"><input type="password" name="mcp_auth_token" id="{prefix}-mcp_auth_token" value="" placeholder="{token_ph}" autocomplete="new-password"></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_header"><span class="row-title">Header 名</span>'
        '<span class="row-key">auth.header</span></label>'
        f'<div class="row-control"><input type="text" name="mcp_auth_header" id="{prefix}-mcp_auth_header" value="{auth_header_val}" placeholder="X-API-Key（api_key）或自定义 header 名"></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_username"><span class="row-title">Basic 用户名</span>'
        '<span class="row-key">auth.username</span></label>'
        f'<div class="row-control"><input type="text" name="mcp_auth_username" id="{prefix}-mcp_auth_username" value="{auth_user_val}" placeholder="basic 用户名（非密钥，可回显）"></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_password"><span class="row-title">Basic 密码</span>'
        '<span class="row-key">auth.password</span></label>'
        f'<div class="row-control"><input type="password" name="mcp_auth_password" id="{prefix}-mcp_auth_password" value="" placeholder="{pwd_ph}" autocomplete="new-password"></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_auth_clear"><span class="row-title">清除密钥</span>'
        '<span class="row-key">auth.clear</span></label>'
        f'<div class="row-control"><input type="checkbox" name="mcp_auth_clear" id="{prefix}-mcp_auth_clear" value="1">'
        '<span class="hint">勾选后保存将删除已保存的密钥</span></div></div>'
    )
    hint = ('<span class="hint">名称唯一；地址支持 http(s)/SSE；工具白名单逗号分隔（留空=放行所有工具）；超时秒。'
            '认证：先选方式再填对应字段；密钥框留空 = 保持原值，勾选「清除密钥」才会删除</span>')
    original = f'<input type="hidden" name="mcp_original_name" value="{name}">' if index is not None else ""
    delete_btn = ('<button type="submit" name="mcp_action" value="delete" class="btn danger">删除</button>'
                  if index is not None else "")
    submit_label = "保存" if index is not None else "添加服务器"
    return (
        f'<fieldset class="group"><legend>{_esc(title)} MCP 服务器</legend>'
        '<form method="post" action="/panel/mcp/edit">'
        f'<input type="hidden" name="mcp_index" value="{idx}">{original}'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_name"><span class="row-title">名称</span><span class="row-key">name</span></label>'
        f'<div class="row-control"><input type="text" name="mcp_name" id="{prefix}-mcp_name" value="{name}" placeholder="如 github" required></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_url"><span class="row-title">地址</span><span class="row-key">url</span></label>'
        f'<div class="row-control"><input type="text" name="mcp_url" id="{prefix}-mcp_url" value="{url}" placeholder="https://mcp.example.com/mcp" required></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_tools"><span class="row-title">工具白名单</span><span class="row-key">allowed_tools</span></label>'
        f'<div class="row-control"><input type="text" name="mcp_tools" id="{prefix}-mcp_tools" value="{tools}" placeholder="web_search, fetch_page（逗号分隔，留空=放行所有）"></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_timeout"><span class="row-title">超时（秒）</span><span class="row-key">timeout</span></label>'
        f'<div class="row-control"><div class="range-row"><input class="w-sm" type="number" name="mcp_timeout" id="{prefix}-mcp_timeout" min="1" max="3600" value="{timeout}"></div></div></div>'
        f'<div class="row"><label class="row-info" for="{prefix}-mcp_enabled"><span class="row-title">启用</span><span class="row-key">enabled</span></label>'
        f'<div class="row-control"><input type="checkbox" name="mcp_enabled" id="{prefix}-mcp_enabled" value="1"{checked}></div></div>'
        + auth_rows +
        f'<p class="hint">{hint}</p>'
        '<div class="group-actions">'
        f'<button type="submit" name="mcp_action" value="save" class="btn">{submit_label}</button>'
        + delete_btn +
        '</div></form></fieldset>'
    )

_COMMON_CATEGORIES = ("Connection", "AI", "Behavior", "Bot")
_FEATURE_PAGES = (
    ("files", "文件解析"), ("search", "网页搜索"), ("automation", "自动化"), ("plugins", "插件"),
)


def _settings_link(url, label):
    return f'<a class="cat" href="{_esc(url)}">{_esc(label)}</a>'


def _category_links(categories, labels):
    return "".join(_settings_link(f"/panel?cat={key}", labels.get(key, key)) for key in categories)


def _render_settings_index(cats, labels):
    common = _category_links([key for key in _COMMON_CATEGORIES if key in cats], labels)
    features = "".join(_settings_link(f"/panel?tab={tab}", label) for tab, label in _FEATURE_PAGES)
    return (
        '<section class="group settings-directory"><h2>常用配置</h2>'
        f'<nav class="cats" aria-label="常用配置">{common}</nav></section>'
        '<a class="group settings-advanced" href="/panel?cat=advanced">'
        '<strong>高级配置</strong><span>互动、内容处理、记忆、权限与运行维护</span>'
        '<span class="cfg-caret" aria-hidden="true"></span></a>'
        '<details class="cfg-group settings-directory"><summary class="cfg-summary">'
        '<span class="cfg-caret" aria-hidden="true"></span>功能专页</summary>'
        f'<nav class="cats" aria-label="功能专页">{features}</nav></details>'
    )


def _render_settings_back(category):
    home = category in (*_COMMON_CATEGORIES, "all", "advanced")
    url, label = ("/panel", "配置首页") if home else ("/panel?cat=advanced", "高级配置")
    return f'<a class="settings-back" href="{url}">← 返回{label}</a>'


def _render_advanced_index(cats, labels):
    remaining = set(cats) - set(_COMMON_CATEGORIES)
    groups = []
    for title, keys in CATEGORY_GROUPS:
        included = [key for key in keys if key in remaining]
        if included:
            groups.append((title, included))
            remaining.difference_update(included)
    if remaining:
        groups.append(("其他", [key for key in cats if key in remaining]))
    disclosures = "".join(
        '<details class="cfg-group settings-directory" name="advanced-settings">'
        '<summary class="cfg-summary"><span class="cfg-caret" aria-hidden="true"></span>'
        f'{_esc(title)}</summary><nav class="cats" aria-label="{_esc(title)}">'
        f'{_category_links(keys, labels)}</nav></details>'
        for title, keys in groups
    )
    return _render_settings_back("advanced") + f'<h2 class="settings-section-title">高级配置</h2>{disclosures}'


def _render_config_row(c: dict, extra_badges: str = "") -> str:
    key = c["key"]
    cur = c.get("current") or ""
    badges = []
    if extra_badges:
        badges.append(extra_badges)
    if c.get("secret"):
        badges.append('<span class="badge">密钥</span>')
    if not c.get("hot_reload"):
        badges.append('<span class="badge warn">需重启</span>')
    badges_html = f'<span class="badges">{"".join(badges)}</span>' if badges else ""
    ctype = c["type"]
    input_id = f"cfg-{_esc(key)}"
    has_hint = ctype == "secret" or not c.get("hot_reload")
    control_attrs = f'id="{input_id}"'
    if has_hint:
        control_attrs += f' aria-describedby="{input_id}-help"'
    if ctype == "bool":
        control_attrs += f' aria-labelledby="{input_id}-label"'
    format_picker = key == "FILE_PARSE_FORMATS"
    if format_picker:
        formats = set(str(cur).split(","))
        choices = "".join(
            f'<label class="opt"><input type="checkbox" name="{key}" value="{name}"'
            f'{" checked" if name in formats else ""}>{name.upper()}</label>'
            for name in FILE_PARSE_FORMAT_NAMES
        )
        control = (f'<div class="file-parse-picker" role="group" aria-labelledby="{input_id}-label">'
                   f'<input type="hidden" name="{key}" value="">{choices}</div>')
    elif ctype == "bool":
        checked = ' checked' if str(cur).lower() in ("true", "1") else ""
        control = (f'<input type="hidden" name="{key}" value="false">'
                   f'<input type="checkbox" name="{key}" value="true"{checked} {control_attrs}>')
    elif ctype == "secret":
        control = (f'<input type="password" name="{key}" {control_attrs} placeholder="留空 = 不修改" autocomplete="new-password">'
                   f'<span class="masked">当前：{_esc(cur) if cur else "未设置"}（不显示明文）</span>')
    elif ctype in ("int", "float"):
        attrs = ""
        if c.get("min") is not None:
            attrs += f' min="{c["min"]}"'
        if c.get("max") is not None:
            attrs += f' max="{c["max"]}"'
        attrs += f' step="{c.get("step", 1)}"'
        control = f'<input type="number" name="{key}" {control_attrs} value="{_esc(cur)}"{attrs}>'
    elif ctype in ("textarea", "json"):
        rows = c.get("rows", 6)
        control = f'<textarea name="{key}" {control_attrs} rows="{rows}">{_esc(cur)}</textarea>'
    elif c.get("options"):
        opts = "".join(
            f'<option value="{_esc(o)}"{" selected" if str(o).lower() == str(cur).lower() else ""}>{_esc(o)}</option>'
            for o in c["options"]
        )
        control = f'<select name="{key}" {control_attrs}>{opts}</select>'
    else:
        control = f'<input type="text" name="{key}" {control_attrs} value="{_esc(cur)}">'
    hint = ""
    if ctype == "secret":
        hint = f'<span id="{input_id}-help" class="hint">密钥不显示明文；留空提交不会覆盖现有值</span>'
        if key == "SEARCH_DEEPSEEK_API_KEY":
            hint += ('<label class="opt"><input type="checkbox" name="clear_search_key" value="true">'
                     '清除专用 Key，复用聊天 Key</label>')
        elif key in ANALYSIS_API_KEYS and cur:
            hint += (f'<label class="opt"><input type="checkbox" name="clear_{key}" value="true">'
                     '清除已保存的密钥</label>')
    elif not c.get("hot_reload"):
        hint = f'<span id="{input_id}-help" class="hint">已保存到 .env，部分配置将在服务器重启后生效</span>'
    checkbox = ctype == "bool"
    label = (
        f'<span class="row-title" id="{input_id}-label">{_esc(c["description"])}</span>'
        if checkbox or format_picker else
        f'<label class="row-title" for="{input_id}">{_esc(c["description"])}</label>'
    )
    if checkbox:
        control = f'<label for="{input_id}" class="check-control">{control}</label>'
    return (
        '<div class="row">'
        f'<div class="row-info">{label}'
        f'<span class="row-key">{_esc(key)}</span>{badges_html}</div>'
        f'<div class="row-control">{control}{hint}</div>'
        '</div>'
    )

