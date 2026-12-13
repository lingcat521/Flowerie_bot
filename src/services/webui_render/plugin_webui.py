"""宿主管理插件 Web UI 的文档、主题和导航。"""
from src.services.webui_render.assets import render_template
from src.services.webui_render.graphics import heading_art
from src.services.webui_render.i18n_runtime import html_lang_dir, request_tr
from src.services.webui_render.pages import render_message
from src.services.webui_render.theme import PANEL_ASSET_VER, theme_body_class
from src.services.webui_render.util import _esc


def render_plugin_webui_page(plugin_name: str, page_title: str, page_desc: str,
                            dsl_html: str, error: str = "", plugin_id: str = "",
                            plugin_tabs: list = None, hook_error: str = "",
                            *, theme: str = "default") -> str:
    """将已净化的 HTML 或已转义的 DSL 放入零 JS 主题外壳。"""
    tabs = []
    for tab in plugin_tabs or []:
        active = ' class="cat active" aria-current="page"' if tab.get("active") else ' class="cat"'
        tabs.append(
            f'<a href="/panel/plugins/webui/{_esc(plugin_id)}/{_esc(tab["id"])}"{active}>'
            f'{_esc(tab["title"])}</a>'
        )
    # 钩子异常前缀翻译，外部错误文本（hook_error）原样保留，由 render_message 统一转义
    feedback = error or (request_tr("plugin.hook_error", "插件数据钩子异常：{hook_error}",
                                    hook_error=hook_error) if hook_error else "")
    lang, direction = html_lang_dir()
    return render_template(
        "plugin.html", css_rev=PANEL_ASSET_VER, theme_class=theme_body_class(theme),
        html_lang=lang, html_dir=direction,
        document_title=request_tr("plugin.doc_title", "花璃 · {plugin_name} · {page_title}",
                                  plugin_name=_esc(plugin_name), page_title=_esc(page_title)),
        plugin_name=_esc(plugin_name), page_title=_esc(page_title),
        description=f'<p class="page-description">{_esc(page_desc)}</p>' if page_desc else "",
        heading_art=heading_art("plugins"),
        plugin_breadcrumb_aria=request_tr("plugin.breadcrumb.aria", "当前位置"),
        plugin_breadcrumb_root=request_tr("plugin.breadcrumb.root", "插件管理"),
        tabs=f'<nav class="cats plugin-page-nav" aria-label="{request_tr("plugin.nav.aria", "插件页面")}">{"".join(tabs)}</nav>' if tabs else "",
        feedback=render_message(feedback, False),
        content="" if error else dsl_html,
    )
