"""Decorative, script-free SVG used by the built-in panel."""
import html as _html
from math import cos, radians, sin


def _svg(view_box, body, css_class, label=""):
    """装饰 SVG：缺省 ``aria-hidden``（纯装饰，相邻文本即无障碍名称）；
    传 ``label`` 时改为 ``role="img" aria-label``，用于承载语义的图标
    （如成功/错误符号——§5.3-3 可访问文本），不改变视觉。"""
    if label:
        return (f'<svg class="{css_class}" viewBox="{view_box}" role="img" '
                f'aria-label="{_html.escape(label)}" focusable="false" '
                f'xmlns="http://www.w3.org/2000/svg">{body}</svg>')
    return (f'<svg class="{css_class}" viewBox="{view_box}" aria-hidden="true" focusable="false" '
            f'xmlns="http://www.w3.org/2000/svg">{body}</svg>')


def _flower():
    petals = "".join(
        f'<ellipse cx="16" cy="9" rx="4" ry="7" transform="rotate({angle} 16 16)"/>'
        for angle in (0, 90, 180, 270)
    )
    return f'<g fill="var(--accent)">{petals}</g><circle cx="16" cy="16" r="2" fill="var(--brand-core,var(--ui-bg))"/>'


def flower(css_class="brand-flower"):
    return _svg("0 0 32 32", _flower(), css_class)


_ICONS = {
    "files": 'M4 2h8l4 4v12H4ZM12 2v5h4M7 10h6m-6 4h6',
    "config": 'M2 5h5m3 0h8M2 10h9m3 0h4M2 15h3m3 0h10 M10 5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Zm4 5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Zm-6 5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z',
    "persona": 'M13 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM4 17v-1a6 6 0 0 1 12 0v1',
    "knowledge": 'M10 5v12M10 5C8 3 5 3 2 4v11c3-1 6-1 8 2 2-3 5-3 8-2V4c-3-1-6-1-8 1Z',
    "profiles": 'M2 5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Zm7 3a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM4 14q3-5 6 0m2-6h3m-3 4h3',
    "admin": 'M10 2 17 5v4c0 4-3 7-7 9-4-2-7-5-7-9V5Zm-3 8 2 2 4-4',
    "qzone": 'M2 5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Zm0 9 5-5 4 4 2-2 5 4m-3-8a1 1 0 1 0-2 0 1 1 0 0 0 2 0Z',
    "private": 'M5 3h10a3 3 0 0 1 3 3v5a3 3 0 0 1-3 3H8l-4 4v-4a3 3 0 0 1-2-3V6a3 3 0 0 1 3-3Zm1 5h8m-8 3h5',
    "nicknames": 'M2 6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Zm4 3h7m-7 3h4',
    "plugins": 'M3 3h5a2 2 0 1 1 4 0h5v5a2 2 0 1 1 0 4v5h-5a2 2 0 1 0-4 0H3Z',
    "search": 'M14 8a6 6 0 1 1-12 0 6 6 0 0 1 12 0Zm-2 4 6 6',
    "automation": 'm11 2-8 10h6l-1 6 9-10h-6l1-6Z',
    "appearance": 'M10 2c5 0 8 3 8 7 0 2-2 3-4 3h-1a2 2 0 0 0-1 3c0 2-1 3-3 3-4 0-7-4-7-8a8 8 0 0 1 8-8ZM6 9h.1M9 6h.1M13 6h.1',
    "logs": 'M2 5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Zm4 2 3 3-3 3m5 0h3',
    "account": 'M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Zm-5-2a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM4 15q6-6 12 0',
    "logout": 'M9 3H4a1 1 0 0 0-1 1v12a1 1 0 0 0 1 1h5m0-7h8m-3-3 3 3-3 3',
    "lock": 'M5 9V6a5 5 0 0 1 10 0v3M4 9h12a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Zm6 4v2',
    "ok": 'M3 10l5 5 9-10',
    "external": 'M11 3h6v6m0-6L8 12M8 4H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h11a1 1 0 0 0 1-1v-4',
    "error": 'M10 5v6m0 4h.1M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z',
}


def icon(name, css_class="nav-icon", label=""):
    return _svg("0 0 20 20", f'<path fill="none" stroke="currentColor" stroke-width="1.5" '
                f'stroke-linecap="round" stroke-linejoin="round" d="{_ICONS[name]}"/>', css_class, label)


def _path(d, css_class=""):
    return f'<path class="{css_class}" d="{d}"/>'


def _rect(x, y, width, height, radius, css_class=""):
    return (f'<rect x="{x}" y="{y}" width="{width}" height="{height}" '
            f'rx="{radius}" class="{css_class}"/>')


def _circle(x, y, radius, css_class=""):
    return f'<circle cx="{x}" cy="{y}" r="{radius}" class="{css_class}"/>'


_SHIELD = "M80 8L124 24V42Q122 62 80 74Q38 62 36 42V24Z"
_HEADING_ART = {
    "config": _path("M16 20h128M16 40h128M16 60h128") + "".join(
        _circle(x, y, 6, "art-accent art-surface") for x, y in ((48, 20), (112, 40), (76, 60))
    ),
    "persona": _rect(62, 8, 64, 60, 8) + _rect(34, 16, 64, 60, 8, "art-raised art-accent")
    + _circle(66, 36, 8, "art-accent") + _path("M50 62Q66 44 82 62", "art-accent"),
    "knowledge": _rect(30, 8, 100, 52, 6, "art-raised") + _rect(24, 14, 100, 52, 6, "art-raised")
    + _rect(18, 20, 100, 52, 6, "art-raised art-accent") + _path("M30 36h68M30 46h68"),
    "profiles": _path("M28 18L132 62M132 18L28 62") + _circle(80, 40, 12, "art-selected art-accent")
    + "".join(_circle(x, y, 5, "art-raised") for x in (28, 132) for y in (18, 62)),
    "admin": _path(_SHIELD) + '<g transform="translate(24 12) scale(.7)">'
    + _path(_SHIELD, "art-accent") + "</g>" + _path("M65 40l11 11 21-22", "art-accent"),
    "qzone": _rect(58, 8, 78, 54, 6) + _rect(22, 20, 88, 52, 6, "art-raised art-accent")
    + _circle(88, 34, 4, "art-accent") + _path("M32 62l19-20 16 15 9-8 24 13", "art-accent"),
    "private": _path("M76 12h52q8 0 8 8v24q0 8-8 8v8l-12-8H76q-8 0-8-8V20q0-8 8-8Z")
    + _path("M32 30h60q8 0 8 8v20q0 8-8 8H44l-12 8v-8q-8 0-8-8V38q0-8 8-8Z", "art-raised art-accent")
    + _path("M39 43h46M39 53h31"),
    "nicknames": "".join(
        _rect(x, y, 100, 18, 6, "art-raised art-accent" if y == 54 else "art-raised")
        + _circle(x + 12, y + 9, 3) + _path(f"M{x + 23} {y + 9}h40")
        for x, y in ((20, 10), (40, 32), (20, 54))
    ),
    "plugins": _path("M74 22h8M74 54h8M62 34v8M94 34v8") + "".join(
        _rect(x, y, 24, 24, 4, "art-selected art-accent" if (x, y) == (82, 42) else "art-raised")
        for x in (50, 82) for y in (10, 42)
    ),
    "search": _circle(66, 34, 23, "art-accent") + _path("M83 51l26 21", "art-accent art-handle")
    + _path("M18 20h16M12 36h18"),
    "automation": _rect(8, 26, 36, 28, 6, "art-raised") + _rect(62, 26, 36, 28, 6, "art-selected art-accent")
    + _rect(116, 26, 36, 28, 6, "art-raised") + _path("M46 40h13l-4-4m4 4-4 4m45-4h13l-4-4m4 4-4 4"),
    "appearance": _rect(22, 16, 36, 48, 6, "art-input") + _rect(62, 16, 36, 48, 6, "art-raised")
    + _rect(102, 16, 36, 48, 6, "art-selected") + _rect(114, 34, 12, 12, 3, "art-solid"),
    "logs": "".join(_path(f"M20 {y}h120") + _circle(20, y, 3, "art-solid" if y == 60 else "art-raised")
                    for y in (20, 40, 60)) + _path("M76 60h40", "art-accent"),
    "account": _circle(80, 40, 30) + _circle(80, 30, 9, "art-accent")
    + _path("M60 58Q80 34 100 58", "art-accent") + _path("M25 40h16M119 40h16"),
}


# Workspace illustrations follow the same line weight and semantic theme colors as 2.x.
_ICONS.update({
    "add": "M10 3v14M3 10h14",
    "warning": "M8.6 3.6a1.6 1.6 0 0 1 2.8 0l6.7 11.6a1.6 1.6 0 0 1-1.4 2.4H3.3a1.6 1.6 0 0 1-1.4-2.4ZM10 8v3.5m0 2.7v.1",
    "plug": "M7 2v5m6-5v5M4 7h12v2a6 6 0 0 1-12 0Zm6 8v3",
    "qq": "M4.8 9C4.8 4.7 6.9 2 10 2s5.2 2.7 5.2 7c1.7 2 2.5 4.1 2 5.1-.4.6-1.2.1-2.2-.9-.3 1-.8 1.7-1.4 2.2 2.9 2.2-.2 3.3-3.6 2-3.4 1.3-6.5.2-3.6-2-.6-.5-1.1-1.2-1.4-2.2-1 1-1.8 1.5-2.2.9-.5-1 .3-3.1 2-5.1ZM5 9q5 2 10 0M8.4 6.3v.5m3.2-.5v.5",
    "wechat": "M6.6 13.1 3 15l1-3.1A5 5 0 0 1 2 8c0-3 2.8-5.4 6.3-5.4 3.2 0 5.8 2 6.2 4.5M6 7h.1M10 7h.1M18 12.4c0 1.2-.5 2.2-1.5 3l.6 2.3-2.6-1.3a6 6 0 0 1-1.7.2c-2.9 0-5.2-1.9-5.2-4.2s2.3-4.2 5.2-4.2 5.2 1.9 5.2 4.2ZM11.2 12h.1m3 0h.1",
    "instagram": "M7 2h6q5 0 5 5v6q0 5-5 5H7q-5 0-5-5V7q0-5 5-5Zm6.6 8a3.6 3.6 0 1 1-7.2 0 3.6 3.6 0 1 1 7.2 0ZM14.5 5.5h.1",
    "feishu": "M2 4.5q4.2 5 10.8 2.5L18 5l-3.6 7.3Q12 17.5 6.7 16L2 14.6l5.3-2.5Q3 10 2 4.5Zm5.3 7.6 7.5-3.7",
    "telegram": "M2 8.5 18 2l-4.8 16-4.4-6.7L2 8.5Zm6.8 2.8L18 2M8.8 11.3 7 16l3.4-2.3",
    "x": "M2.5 2.5h4.8l10.2 15h-4.8ZM16.5 2.5l-5.8 6.6m-1.4 1.8-5.8 6.6",
    "gamepad": "M7 5h6q3 0 4 4l1 5q.4 3-2.4 2l-3-3H7.4l-3 3Q1.6 17 2 14l1-5q1-4 4-4ZM5 9.5h3m-1.5-1.5v3m5.5-1h.1m2-2h.1",
    "overview": "".join(
        f"M{x} {y}h3q1.5 0 1.5 1.5v3q0 1.5-1.5 1.5h-3q-1.5 0-1.5-1.5v-3q0-1.5 1.5-1.5Z"
        for x in (3.5, 13.5) for y in (2, 12)
    ),
    "platform": "M2 3h16v11H2Zm5 15h6m-3-4v4M5 7h10M5 10h6",
    "connections": "M7 6H5a4 4 0 0 0 0 8h3m4-8h3a4 4 0 0 1 0 8h-2M6 10h8",
    "diagnostics": "M2 10h4l2-6 4 12 2-6h4",
    "upgrade": "M10 14V2m-4 4 4-4 4 4M3 12v6h14v-6",
    "scope": "M7 3h6v5H7Zm-5 9h6v5H2Zm10 0h6v5h-6ZM10 8v2H5v2m5-2h5v2",
    "uninstall": "M3 5h14M7 5V2h6v3M5 5l1 13h8l1-13M8 8v7m4-7v7",
})


_LEGACY_SYMBOLS = {
    "🐧": "qq", "💬": "wechat", "📷": "instagram", "🐦": "feishu", "𝕏": "x",
    "✈": "telegram", "🎮": "gamepad", "🎬": "qzone", "📊": "overview", "🔌": "plug",
    "🧩": "plugins", "⚙": "config", "📈": "diagnostics", "🏠": "account",
}


def platform_symbol(platform_id, legacy_icon=""):
    """Map stored platform metadata to trusted local paths, never to raw HTML."""
    if platform_id in {"qq", "wechat", "instagram", "feishu", "x", "telegram"}:
        return platform_id
    if platform_id == "discord":
        return "gamepad"
    key = str(legacy_icon).rstrip("\ufe0f")
    return key if key in _ICONS else _LEGACY_SYMBOLS.get(key, "plug")


_HEADING_ART.update({
    "qq": _rect(25, 12, 76, 39, 10, "art-raised") + _path("M39 25h36M39 36h21")
          + _rect(71, 33, 64, 34, 9, "art-selected art-accent") + _path("M84 50h38", "art-accent"),
    "wechat": _path("M36 44v-6a39 30 0 0 1 78 0v6") + _rect(27, 34, 17, 25, 6, "art-raised")
              + _rect(106, 34, 17, 25, 6, "art-raised") + _path("M114 59q0 10-22 10H74M58 35h34M58 45h22", "art-accent"),
    "instagram": _rect(34, 7, 86, 65, 15, "art-raised") + _circle(77, 38, 20, "art-accent")
                 + _circle(105, 21, 3, "art-selected art-accent") + _path("M69 39l6 6 11-13", "art-accent"),
    "feishu": _rect(44, 8, 72, 64, 5, "art-raised") + _path("M73 26h28M73 41h28M73 56h20")
              + _path("M54 25l4 4 7-8M54 40l4 4 7-8M54 55l4 4 7-8", "art-accent"),
    "x": _rect(28, 9, 104, 62, 12, "art-raised") + _path("M58 20H70L101 60H89ZM100 20L84 37M76 44L60 60", "art-accent"),
    "overview": "".join(_rect(x, y, 42, 24, 4, "art-selected art-accent" if x == 30 else "art-raised")
                          for x in (30, 84) for y in (10, 44)),
    "platform": _rect(26, 10, 108, 50, 6, "art-raised") + _path("M80 60v10M58 70h44")
                + _rect(40, 22, 30, 24, 4, "art-selected art-accent") + _path("M82 28h38M82 38h26"),
    "connections": _rect(16, 24, 42, 32, 8, "art-raised") + _rect(102, 24, 42, 32, 8, "art-selected art-accent")
                   + _path("M58 40h44M70 33l10 7-10 7", "art-accent"),
    "diagnostics": _rect(12, 10, 136, 60, 6, "art-raised")
                   + _path("M24 42h25l10-20 20 38 13-22h44", "art-accent"),
    "upgrade": _rect(32, 38, 96, 32, 6, "art-raised")
               + _path("M80 52V10M64 26l16-16 16 16", "art-accent"),
    "scope": _rect(62, 8, 36, 22, 4, "art-selected art-accent")
             + _rect(22, 50, 44, 22, 4, "art-raised") + _rect(94, 50, 44, 22, 4, "art-raised")
             + _path("M80 30v10H44v10m36-10h36v10", "art-accent"),
    "uninstall": _rect(52, 22, 56, 48, 4, "art-raised")
                 + _path("M44 22h72M66 22V10h28v12M70 34v24m20-24v24", "art-accent"),
})


def heading_art(tab):
    return _svg("0 0 160 80", _HEADING_ART["knowledge" if tab == "files" else tab], "heading-art")


def auth_art(page):
    if page == "login":
        orbit = _circle(180, 180, 84, "art-accent") + _circle(180, 180, 136, "art-accent")
        points = "".join(_circle(round(180 + 136 * cos(radians(a)), 2),
                                 round(180 + 136 * sin(radians(a)), 2), 4, "art-solid")
                         for a in (30, 120, 210, 300))
        return _svg("0 0 360 360", orbit + points + _path("M180 180l76 56", "art-accent")
                    + f'<g transform="translate(144 144) scale(2.25)">{_flower()}</g>', "auth-art")
    if page == "register":
        return _svg("0 0 360 360", _rect(100, 50, 180, 220, 16, "art-raised")
                    + _rect(60, 90, 180, 220, 16, "art-raised art-accent")
                    + _circle(150, 155, 20, "art-accent") + _path("M110 216Q150 161 190 216", "art-accent")
                    + _path("M106 245h88M122 266h56"), "auth-art")
    return _svg("0 0 240 240", _path("M120 26l72 27v63q0 59-72 99-72-40-72-99V53Z")
                + _rect(96, 98, 48, 56, 8, "art-raised art-accent")
                + _path("M106 98V86a14 14 0 0 1 28 0v12m-14 24v13", "art-accent"), "auth-art auth-art-lock")


def empty_state(tab, description):
    return f'<div class="empty-state">{icon(tab, "empty-icon")}<p>{description}</p></div>'
