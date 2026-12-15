"""插件 HTML 安全边界（任务书第 1 份 §7/§8）。

旧架构的安全前提是"插件不能输出 HTML"；迁移后插件**提供 HTML 文件**，所以边界必须换成
"HTML 必须经过净化"。本模块只做两件事，都可单测：

1. `sanitize_plugin_html()`：**白名单**净化（基于标准库 `html.parser`，不引入依赖）
   - 标签白名单：结构/表单/表格/文本类；`script/iframe/object/embed/applet/meta/link/base/style` 一律丢弃
   - 属性白名单：按标签 + 全局属性；**任何 `on*` 事件属性一律丢弃**
   - URL 属性（href/src/action/poster）：只允许 http/https/mailto 与站内相对路径；
     `javascript:` / `vbscript:` / `data:` 一律拒绝（任务书 §8 明列）
   - `style` 属性：复用旧 DSL 的黑名单口径（expression/url(/javascript/@import/behavior）
   - 注释 / DOCTYPE / 处理指令 / 未知实体：丢弃或转义
   - 嵌套深度与输出长度双上限；**每次丢弃都记进 report**（测试与运维都看得到）
2. `render_plugin_template()`：受控变量替换 `{{ name }}`
   - 值一律 HTML escape（默认安全），键不存在 → 替换为空并记入 report
   - **不做**循环/条件/表达式/函数调用（禁止 `eval`/`exec`/任意对象访问；任务书 §7）
"""
import html
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Tuple

# ---- 标签白名单（结构 / 表单 / 表格 / 文本；不含任何可执行或可外链资源加载的标签） ----
ALLOWED_TAGS = frozenset({
    "div", "span", "p", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
    "form", "label", "input", "select", "option", "optgroup", "textarea", "button", "fieldset", "legend",
    "a", "img", "pre", "code", "blockquote", "hr", "br", "strong", "em", "b", "i", "u", "s", "small",
    "nav", "section", "article", "header", "footer", "main", "aside", "figure", "figcaption",
    "details", "summary", "mark", "time", "abbr", "sup", "sub", "kbd", "samp", "var", "address",
})
VOID_TAGS = frozenset({"br", "hr", "img", "input", "col"})

# ---- 属性白名单 ----
GLOBAL_ATTRS = frozenset({"class", "id", "title", "style", "dir", "lang"})
TAG_ATTRS: Dict[str, frozenset] = {
    "a": frozenset({"href", "target", "rel"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "form": frozenset({"method", "action", "enctype"}),
    "input": frozenset({"type", "name", "value", "placeholder", "required", "checked", "disabled",
                        "readonly", "min", "max", "step", "maxlength", "size", "pattern", "accept"}),
    "select": frozenset({"name", "multiple", "required", "size"}),
    "option": frozenset({"value", "selected", "disabled", "label"}),
    "optgroup": frozenset({"label", "disabled"}),
    "textarea": frozenset({"name", "rows", "cols", "placeholder", "required", "readonly", "maxlength"}),
    "button": frozenset({"type", "name", "value", "disabled"}),
    "label": frozenset({"for"}),
    "table": frozenset({"summary"}),
    "th": frozenset({"colspan", "rowspan", "scope", "abbr"}),
    "td": frozenset({"colspan", "rowspan", "headers"}),
    "col": frozenset({"span"}),
    "colgroup": frozenset({"span"}),
    "details": frozenset({"open"}),
    "time": frozenset({"datetime"}),
}
URL_ATTRS = frozenset({"href", "src", "action", "poster", "formaction"})
SAFE_SCHEMES = ("http:", "https:", "mailto:")
SAFE_STYLE_BAD = ("expression(", "url(", "image-set(", "-webkit-image-set(",
                  "cross-fade(", "src(", "javascript", "@import", "@font-face",
                  "behavior", "-moz-binding", "\\")
_ON_ATTR = re.compile(r"^on[a-z]+$", re.I)
_ATTR_NAME = re.compile(r"^[a-zA-Z][a-zA-Z0-9_:.-]{0,63}$")

#: 需要连内容一起丢弃的标签（必须成对出现，靠闭合标签退出抑制区）
SUPPRESS_TAGS = frozenset({"script", "style", "iframe", "object", "template", "svg",
                           "math", "noscript", "applet", "frameset"})
#: 只丢标签本身（void / 无内容区）：绝不能进抑制计数，否则后面的正文会被一起吞掉
DROP_TAGS = frozenset({"meta", "base", "frame", "param", "source", "track", "embed"})

MAX_DEPTH = 32
MAX_HTML_BYTES = 512 * 1024
MAX_OUT_CHARS = 1024 * 1024


class PluginHtmlError(ValueError):
    """净化阶段的硬错误（超大/不可解析）。"""


def _clean_url_path(s: str):
    """解码 URL 的路径部分（去 query/fragment）并返回规范化文本；非法返回 None。"""
    from urllib.parse import unquote
    raw_path = s.split("#", 1)[0].split("?", 1)[0]
    try:
        decoded = unquote(raw_path)
    except Exception:  # noqa: BLE001 - 解码失败按非法 URL 处理
        return None
    if "\\" in decoded or "\x00" in decoded:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
        return None
    return decoded


def _path_has_dot_segment(s: str) -> bool:
    decoded = _clean_url_path(s)
    if decoded is None:
        return True
    return any(part in (".", "..") for part in decoded.split("/"))


def _safe_url(value: Any, *, allow_relative: bool = True, allow_absolute: bool = True) -> str:
    """URL 属性校验：危险 scheme 一律返回 ""。

    `allow_absolute=False` 用于**表单提交地址**（action/formaction）：只允许站内相对路径，
    防止插件把面板表单（含登录态/token）提交到外部站点。
    """
    s = html.unescape(str(value or "")).strip()
    if not s:
        return ""
    # 反斜杠会被浏览器当路径分隔符（/\evil.example 归一化为外站），统一拒绝
    if "\\" in s:
        return ""
    # 浏览器会剥离 URL 首部/内部的 C0 控制字符与格式字符；这里一律拒绝，避免 \x01javascript: 绕过
    import unicodedata
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F
           or unicodedata.category(ch) in ("Cc", "Cf") for ch in s):
        return ""
    low = s.lower()
    for bad in ("javascript:", "vbscript:", "data:", "file:", "blob:"):
        if low.startswith(bad):
            return ""
    if low.startswith(("http:", "https:", "mailto:")):
        if _path_has_dot_segment(s):
            return ""
        return html.escape(s, quote=True) if allow_absolute else ""
    if allow_relative and (s.startswith("/") or s.startswith("#") or s.startswith("?")) and not s.startswith("//"):
        if _path_has_dot_segment(s):
            return ""
        return html.escape(s, quote=True)
    if allow_relative and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", s):
        if _path_has_dot_segment(s):
            return ""
        return html.escape(s, quote=True)   # 相对路径（pages/x.html）
    return ""


def _safe_action_url(value: Any, action_prefix: str) -> str:
    """表单提交地址只允许本插件 WebUI 页面前缀（防同源管理端点 CSRF）。"""
    s = html.unescape(str(value or "")).strip()
    if not s or not action_prefix:
        return ""
    safe = _safe_url(s, allow_relative=True, allow_absolute=False)
    if not safe:
        return ""
    if "\\" in s or "\x00" in s:
        return ""
    decoded = _clean_url_path(s)
    if decoded is None or "\\" in decoded:
        return ""
    if any(part in (".", "..") for part in decoded.split("/")):
        return ""
    if not decoded.startswith(action_prefix):
        return ""
    return safe


def _strip_css_comments(text: str) -> str:
    """去除 CSS 注释（仅用于危险构造检测；不改变正常输出里的注释）。"""
    out = text
    while "/*" in out:
        start = out.find("/*")
        end = out.find("*/", start + 2)
        if end == -1:
            out = out[:start]
            break
        out = out[:start] + out[end + 2:]
    return out


def _css_unescape(text: str) -> str:
    """按 CSS 转义规则解码（\\hex / \\字符 / 续行），供检测与净化使用。"""
    out: List[str] = []
    i, n = 0, len(text)
    hex_chars = "0123456789abcdefABCDEF"
    while i < n:
        ch = text[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        if text[i] in "\r\n\f":
            if text[i] == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            continue
        j = i
        while j < n and j - i < 6 and text[j] in hex_chars:
            j += 1
        if j > i:
            try:
                cp = int(text[i:j], 16)
            except ValueError:
                cp = 0xFFFD
            if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                cp = 0xFFFD
            out.append(chr(cp))
            i = j
            if i < n and text[i] in " \t\r\n\f":
                if text[i] == "\r" and i + 1 < n and text[i + 1] == "\n":
                    i += 2
                else:
                    i += 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _safe_style(value: Any) -> str:
    s = str(value or "")
    if "\\" in s:
        return ""
    low = _strip_css_comments(_css_unescape(s)).lower()
    if any(bad in low for bad in SAFE_STYLE_BAD):
        return ""
    if "{" in s or "}" in s or "<" in s or ">" in s:
        return ""
    return html.escape(s, quote=True)


class _Sanitizer(HTMLParser):
    def __init__(self, style_prefix: str = "", action_prefix: str = "") -> None:
        super().__init__(convert_charrefs=False)
        self.style_prefix = style_prefix
        self.action_prefix = action_prefix
        self.out: List[str] = []
        self.report: List[str] = []
        self.depth = 0
        self._open: List[str] = []
        self._suppress_depth = 0     # 丢弃 <script>/<style> 等标签时，连内容一起丢

    # ---- 标签 ----
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in SUPPRESS_TAGS:
            # 连内容一起丢：靠对应的闭合标签退出抑制区（void 标签绝不能走这里）
            self._suppress_depth += 1
            self.report.append("drop_tag:%s" % tag)
            return
        if tag == "link":
            rendered = self._render_stylesheet_link(attrs)
            if rendered:
                self.out.append(rendered)
            return
        if tag in DROP_TAGS:
            self.report.append("drop_tag:%s" % tag)
            return
        if tag not in ALLOWED_TAGS:
            self.report.append("drop_tag:%s" % tag)
            return
        if self.depth >= MAX_DEPTH:
            self.report.append("depth_limit:%s" % tag)
            return
        rendered = self._render_attrs(tag, attrs)
        self.out.append("<%s%s>" % (tag, rendered))
        if tag not in VOID_TAGS:
            self._open.append(tag)
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in SUPPRESS_TAGS:
            # 自闭合的 <svg/> / <template/> 没有后续闭合标签：只丢自己，绝不能进抑制计数
            self.report.append("drop_tag:%s" % tag)
            return
        if tag == "link":
            rendered = self._render_stylesheet_link(attrs)
            if rendered:
                self.out.append(rendered)
            return
        if tag in DROP_TAGS or tag not in ALLOWED_TAGS:
            self.report.append("drop_tag:%s" % tag)
            return
        if tag in VOID_TAGS:
            self.handle_starttag(tag, attrs)
            return
        if self.depth >= MAX_DEPTH:
            self.report.append("depth_limit:%s" % tag)
            return
        # 非 void 标签的自闭合写成显式成对标签：良构、不残留未闭合 DOM
        self.out.append("<%s%s></%s>" % (tag, self._render_attrs(tag, attrs), tag))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in SUPPRESS_TAGS:
            if self._suppress_depth:
                self._suppress_depth -= 1
            return
        if tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        if tag in self._open:
            while self._open:
                top = self._open.pop()
                self.depth = max(0, self.depth - 1)
                self.out.append("</%s>" % top)
                if top == tag:
                    break

    def _render_stylesheet_link(self, attrs) -> str:
        """<link> 特例：只放行"本插件 static 下的样式表"，其余（外链/其他 rel）一律丢弃。

        为什么需要它：任务书 §13 允许插件自带 CSS；但外链样式表是数据外泄面，
        所以既要求同源、又要求落在 **本插件** 的 /static/ 前缀下。
        """
        rel = href = ""
        for name, value in attrs:
            key = str(name or "").lower()
            if key == "rel":
                rel = str(value or "").lower().strip()
            elif key == "href":
                href = str(value or "").strip()
        if rel != "stylesheet":
            self.report.append("drop_tag:link(rel=%s)" % (rel or "?"))
            return ""
        safe = _safe_url(href, allow_relative=True, allow_absolute=False)
        prefix = self.style_prefix
        if not safe or not prefix or "\\" in href:
            self.report.append("drop_url:href@link")
            return ""
        decoded = _clean_url_path(html.unescape(href).strip())
        if decoded is None or not decoded.startswith(prefix):
            self.report.append("drop_url:href@link")
            return ""
        rest = decoded[len(prefix):]
        if not rest or any(part in ("", ".", "..") for part in rest.split("/")):
            self.report.append("drop_url:href@link")
            return ""
        return '<link rel="stylesheet" href="%s">' % safe

    def _render_attrs(self, tag, attrs) -> str:
        allowed = GLOBAL_ATTRS | TAG_ATTRS.get(tag, frozenset())
        parts = []
        for name, value in attrs:
            name = str(name or "").lower()
            if not _ATTR_NAME.match(name):
                self.report.append("drop_attr:%s@%s" % (name, tag))
                continue
            if _ON_ATTR.match(name):
                self.report.append("drop_event_attr:%s@%s" % (name, tag))
                continue
            if name not in allowed:
                self.report.append("drop_attr:%s@%s" % (name, tag))
                continue
            if name == "style":
                safe = _safe_style(value)
                if not safe:
                    self.report.append("drop_style@%s" % tag)
                    continue
                parts.append('style="%s"' % safe)
                continue
            if name in URL_ATTRS:
                if name in ("action", "formaction"):
                    # 表单提交地址只能回到本插件 WebUI 前缀（防跨端点 CSRF/提权）
                    safe = _safe_action_url(value, self.action_prefix)
                else:
                    safe = _safe_url(value, allow_relative=True, allow_absolute=True)
                if not safe:
                    self.report.append("drop_url:%s@%s" % (name, tag))
                    continue
                parts.append('%s="%s"' % (name, safe))
                continue
            parts.append('%s="%s"' % (name, html.escape(html.unescape(str(value or "")), quote=True)))
        return (" " + " ".join(parts)) if parts else ""

    # ---- 文本与其它 ----
    def handle_data(self, data):
        if self._suppress_depth:
            return
        self.out.append(html.escape(data, quote=False))

    def handle_entityref(self, name):
        if self._suppress_depth:
            return
        self.out.append(html.escape(html.unescape("&%s;" % name), quote=False))

    def handle_charref(self, name):
        if self._suppress_depth:
            return
        self.out.append(html.escape(html.unescape("&#%s;" % name), quote=False))

    def handle_comment(self, data):
        self.report.append("drop_comment")

    def handle_decl(self, decl):
        self.report.append("drop_decl")

    def handle_pi(self, data):
        self.report.append("drop_pi")

    def unknown_decl(self, data):
        self.report.append("drop_unknown_decl")


def sanitize_plugin_html(raw: Any, *, style_prefix: str = "",
                         action_prefix: str = "") -> Tuple[str, List[str]]:
    """净化插件 HTML：返回 (安全 HTML, 丢弃项报告)。任何异常都降级为空串 + 报告。

    style_prefix：允许出现的 <link rel="stylesheet"> 前缀（通常是
    /panel/plugins/webui/<pid>/static/）。为空则任何样式表链接都会被丢弃。
    action_prefix：表单 action/formaction 允许的站内路径前缀（通常是
    /panel/plugins/webui/<pid>/）；为空则拒绝所有表单提交地址（默认更安全）。
    插件 HTML 可以是整页（<html>/<head>/<body> 会被剥掉，只保留内容）或片段。
    """
    text = "" if raw is None else str(raw)
    if len(text.encode("utf-8", errors="ignore")) > MAX_HTML_BYTES:
        raise PluginHtmlError("HTML 超过 %d KB 上限" % (MAX_HTML_BYTES // 1024))
    parser = _Sanitizer(style_prefix=style_prefix, action_prefix=action_prefix)
    try:
        parser.feed(text)
        parser.close()
    except Exception as exc:  # noqa: BLE001 - 解析异常不允许把原文交出去
        return "", ["parse_error:%s" % type(exc).__name__]
    out = "".join(parser.out)
    if len(out) > MAX_OUT_CHARS:
        return out[:MAX_OUT_CHARS], parser.report + ["truncated"]
    return out, parser.report


_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]{0,63})\s*\}\}")


def render_plugin_template(template: str, context: Dict[str, Any]) -> Tuple[str, List[str]]:
    """受控变量替换：`{{ key }}` → HTML escape 后的值；未知键替换为空并记入报告。

    只做**扁平字典**查值：不支持表达式、循环、条件、函数调用或属性链以外的访问。
    """
    missing: List[str] = []
    ctx = {str(k): ("" if v is None else str(v)) for k, v in (context or {}).items()}

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        if key in ctx:
            return html.escape(ctx[key], quote=True)
        missing.append(key)
        return ""

    return _VAR_RE.sub(_sub, template or ""), missing


# ---------------------------------------------------------------- 插件 CSS（任务书 §13）
MAX_CSS_BYTES = 256 * 1024
_CSS_IMPORT_RE = re.compile(r"@import[^;]*;?", re.I)
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)([^)'\"]*)\1\s*\)", re.I)
_CSS_DANGEROUS = ("expression(", "javascript:", "vbscript:", "behavior:", "-moz-binding")
_CSS_OTHER_URL_FUNCS = ("image-set(", "-webkit-image-set(", "cross-fade(", "src(", "@font-face")
_CSS_FINAL_BAD = ("@import", "url(", "image-set(", "-webkit-image-set(", "cross-fade(",
                  "src(", "@font-face", "expression(", "javascript:", "vbscript:",
                  "behavior:", "-moz-binding", "</style")


def sanitize_plugin_css(raw: Any) -> Tuple[str, List[str]]:
    """插件 CSS 净化：去掉能外链/执行/越界的构造，返回 (css, 报告)。

    规则（任务书 §8/§13）：
    - 先做 CSS 转义解码（防 @\\69 mport / url(\\68 ttps://...) 绕过）
    - 删除 `@import`（外部样式加载 → 数据外泄面）
    - `url(...)` 只允许**站内相对路径**（禁止 http(s)://、//、data:、javascript:、..）
    - 删除 `expression(` / `javascript:` / `behavior:` / `-moz-binding` 等历史执行面
    - 拒绝 image-set()/src() 等其它可引用外部资源的构造（fail-closed）
    - 危险串删除先于 URL/@import 扫描，且最终输出再做一次全量复查，避免删除拼接出新构造
    - 大小上限
    """
    text = "" if raw is None else str(raw)
    if len(text.encode("utf-8", errors="ignore")) > MAX_CSS_BYTES:
        raise PluginHtmlError("CSS 超过 %d KB 上限" % (MAX_CSS_BYTES // 1024))
    report: List[str] = []
    if "\x00" in text:
        report.append("drop_css_unsafe")
        return "", report
    css = _css_unescape(text)
    view_low = _strip_css_comments(css).lower()
    css_low = css.lower()
    # 注释拆词（@im/**/port）在部分解析器下可能被拼接：仅当注释视图出现而原文没有时 fail-closed
    for marker in ("@import", "url(") + _CSS_OTHER_URL_FUNCS:
        if marker in view_low and marker not in css_low:
            report.append("drop_css_unsafe")
            return "", report
    for bad in _CSS_OTHER_URL_FUNCS:
        if bad in view_low:
            report.append("drop_css_unsafe:%s" % bad)
            return "", report

    # 1) 先移除危险构造（反复直到稳定），这样后续删除 @import/url 不会拼回危险串
    for _ in range(8):
        changed = False
        low = css.lower()
        for bad in _CSS_DANGEROUS:
            if bad in low:
                report.append("drop_css_construct:%s" % bad)
                css = re.sub(re.escape(bad), "", css, flags=re.I)
                changed = True
        if not changed:
            break
    if any(bad in css.lower() for bad in _CSS_DANGEROUS):
        report.append("drop_css_unsafe")
        return "", report

    # 2) 删除 @import（循环到稳定，防删除拼接）
    for _ in range(8):
        new_css = _CSS_IMPORT_RE.sub(
            lambda m: (report.append("drop_import"), "")[1], css)
        if new_css == css:
            break
        css = new_css
    if "@import" in css.lower():
        report.append("drop_css_unsafe")
        return "", report

    # 3) url(...) 白名单：只允许站内相对路径；先替换成占位符，最终复查后再还原
    urls: List[str] = []

    def _url_sub(match: "re.Match") -> str:
        raw_url = _strip_css_comments(match.group(2) or "").strip()
        low = raw_url.lower()
        path_part = raw_url.split("#", 1)[0].split("?", 1)[0]
        bad = (not raw_url
               or low.startswith(("http:", "https:", "//", "data:", "javascript:",
                                  "vbscript:", "file:", "blob:"))
               or bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw_url))
               or "\\" in raw_url or "\x00" in raw_url
               or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url)
               or any(part in (".", "..") for part in path_part.split("/"))
               or any(ch in raw_url for ch in ("'", '"', ")", "(")))
        if bad:
            report.append("drop_url:%s" % low[:24])
            return "none"
        urls.append(raw_url)
        return "\x00CSSURL%d\x00" % (len(urls) - 1)

    css = _CSS_URL_RE.sub(_url_sub, css)

    # 4) 删除 </style 闭合逃逸（循环到稳定）
    if "</style" in css.lower():
        report.append("drop_style_close")
        for _ in range(8):
            new_css = re.sub(r"</style", "", css, flags=re.I)
            if new_css == css:
                break
            css = new_css

    # 5) 最终 fail-closed 复查（此时不应再有任何 url()/@import/危险构造）
    final_low = css.lower()
    for marker in _CSS_FINAL_BAD:
        if marker in final_low:
            report.append("drop_css_unsafe")
            return "", report
    if "\\" in css:
        report.append("drop_css_unsafe")
        return "", report
    for idx, raw_url in enumerate(urls):
        css = css.replace("\x00CSSURL%d\x00" % idx, "url('%s')" % raw_url)
    return css, report
