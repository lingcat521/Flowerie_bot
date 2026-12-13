"""platform_nav 单测：导航结构、URL 生成、零 JS 渲染、旧书签重定向。

契约源：docs/3.0/design.md §7 + 3.0.0.txt §4。全部为纯本机构造数据，无真机/真网络。[FIXTURE]
"""
import pytest

from src.identity.models import AccountRecord, PlatformRecord
from src.services.webui_render.platform_nav import (
    ACCOUNT_PAGES,
    ADD_ACCOUNT_URL,
    APPS_URL,
    LEGACY_ROUTE_MAP,
    OVERVIEW_URL,
    SECTION_APPS,
    SECTION_OTHER,
    SECTION_OVERVIEW,
    SECTION_PLATFORM,
    SECTION_SYSTEM,
    SYSTEM_URL,
    account_workspace_url,
    add_account_url,
    build_platform_nav,
    platform_home_url,
    render_platform_nav_html,
    resolve_legacy_route,
)

NOW = 1_700_000_000.0


def _platform(platform_id, display_name="", icon="", kind="onebot", built_in=False):
    return PlatformRecord(
        platform_id=platform_id,
        display_name=display_name or platform_id,
        icon=icon,
        kind=kind,
        built_in=built_in,
    )


def _account(platform_id, account_id, display_name="", status="active"):
    return AccountRecord(
        account_id=account_id,
        platform_id=platform_id,
        display_name=display_name or account_id,
        status=status,
        created_at=NOW,
        updated_at=NOW,
    )


def _basic_nav():
    platforms = [
        _platform("qq", "QQ", "🐧", built_in=True),
        _platform("wechat", "微信", "💬", built_in=True),
        _platform("telegram", "Telegram", "✈️", kind="custom"),
    ]
    accounts = [
        _account("qq", "acc_aaaaaaaa", "主号"),
        _account("qq", "acc_bbbbbbbb", "小号"),
        _account("wechat", "acc_cccccccc", "工作微信"),
        _account("telegram", "acc_dddddddd", "电报喵"),
    ]
    return platforms, accounts


# --- build_platform_nav 结构 ---


def test_build_order_matches_design_section4():
    platforms, accounts = _basic_nav()
    nav = build_platform_nav(platforms, accounts)
    assert [item.platform_id for item in nav] == [
        "overview", "qq", "wechat", "telegram", "apps", "system",
    ]
    assert [item.section for item in nav] == [
        SECTION_OVERVIEW, SECTION_PLATFORM, SECTION_PLATFORM,
        SECTION_OTHER, SECTION_APPS, SECTION_SYSTEM,
    ]


def test_builtin_platforms_absent_when_not_added():
    nav = build_platform_nav([], [])
    assert [item.platform_id for item in nav] == ["overview", "apps", "system"]
    # 没有任何已添加软件时，软件分组为空（渲染时不输出该分组）
    assert not any(item.section == SECTION_PLATFORM for item in nav)


def test_builtin_order_is_fixed_regardless_of_input_order():
    platforms = [
        _platform("x", "X / Twitter", "𝕏", built_in=True),
        _platform("qq", "QQ", "🐧", built_in=True),
        _platform("feishu", "飞书", "🐦", built_in=True),
    ]
    nav = build_platform_nav(platforms, [])
    assert [item.platform_id for item in nav] == ["overview", "qq", "feishu", "x", "apps", "system"]


def test_custom_platform_auto_joins_other_section_sorted():
    platforms = [
        _platform("telegram", "Telegram", "✈️", kind="custom"),
        _platform("discord", "Discord", "🎮", kind="custom"),
        _platform("qq", "QQ", "🐧", built_in=True),
    ]
    nav = build_platform_nav(platforms, [])
    others = [item for item in nav if item.section == SECTION_OTHER]
    assert [item.platform_id for item in others] == ["discord", "telegram"]  # 按展示名排序
    # 自定义软件自动出现，无需注册任何额外配置
    assert all(item.section == SECTION_OTHER for item in others)


def test_accounts_attached_with_url_and_input_order():
    platforms, accounts = _basic_nav()
    nav = build_platform_nav(platforms, accounts)
    qq = next(item for item in nav if item.platform_id == "qq")
    assert [a.account_id for a in qq.accounts] == ["acc_aaaaaaaa", "acc_bbbbbbbb"]
    assert qq.accounts[0].url == "/panel/platforms/qq/accounts/acc_aaaaaaaa"
    assert qq.accounts[0].account_display == "主号"
    wechat = next(item for item in nav if item.platform_id == "wechat")
    assert wechat.accounts[0].platform_id == "wechat"


def test_orphan_accounts_are_dropped():
    platforms = [_platform("qq", "QQ", "🐧", built_in=True)]
    accounts = [_account("qq", "acc_aaaaaaaa", "主号"), _account("wechat", "acc_cccccccc", "孤儿")]
    nav = build_platform_nav(platforms, accounts)
    assert sum(len(item.accounts) for item in nav) == 1


def test_active_marking_for_platform_and_account():
    platforms, accounts = _basic_nav()
    nav = build_platform_nav(platforms, accounts, current_platform="wechat", current_account="acc_cccccccc")
    wechat = next(item for item in nav if item.platform_id == "wechat")
    assert wechat.active is True
    assert wechat.accounts[0].active is True
    qq = next(item for item in nav if item.platform_id == "qq")
    assert qq.active is False
    assert all(a.active is False for a in qq.accounts)
    # 没有匹配账号时，平台自身仍可高亮
    nav2 = build_platform_nav(platforms, accounts, current_platform="telegram")
    assert next(i for i in nav2 if i.platform_id == "telegram").active is True
    assert next(i for i in nav2 if i.platform_id == "telegram").accounts[0].active is False


def test_synthetic_entries_active_by_current_platform():
    platforms, accounts = _basic_nav()
    for platform_id, url in (("overview", OVERVIEW_URL), ("apps", APPS_URL), ("system", SYSTEM_URL)):
        nav = build_platform_nav(platforms, accounts, current_platform=platform_id)
        item = next(i for i in nav if i.platform_id == platform_id)
        assert item.active is True
        assert item.url == url
        assert item.accounts == []


def test_status_and_pending_injection():
    platforms, accounts = _basic_nav()
    status_map = {"acc_aaaaaaaa": "online", "acc_cccccccc": "unclaimed"}
    pending_map = {"acc_aaaaaaaa": 5, "acc_bbbbbbbb": 1}
    nav = build_platform_nav(platforms, accounts, status_map=status_map, pending_map=pending_map)
    qq = next(item for item in nav if item.platform_id == "qq")
    assert qq.accounts[0].status == "online"
    assert qq.accounts[0].pending_count == 5
    assert qq.accounts[1].pending_count == 1
    assert qq.pending_count == 6  # 平台级聚合
    assert qq.status == "online"  # 任一在线 → 平台在线
    wechat = next(item for item in nav if item.platform_id == "wechat")
    assert wechat.accounts[0].status == "unclaimed"
    assert wechat.status == "unclaimed"
    # 未注入的账号默认离线、计数为 0
    tg = next(item for item in nav if item.platform_id == "telegram")
    assert tg.accounts[0].status == "offline"
    assert tg.accounts[0].pending_count == 0
    assert tg.status == "offline"


def test_unclaimed_and_disabled_records_fall_back():
    platforms = [_platform("qq", "QQ", "🐧", built_in=True)]
    accounts = [
        _account("qq", "acc_aaaaaaaa", "待认领", status="unclaimed"),
        _account("qq", "acc_bbbbbbbb", "已停用", status="disabled"),
    ]
    nav = build_platform_nav(platforms, accounts)
    statuses = [a.status for a in nav[1].accounts]
    assert statuses == ["unclaimed", "disabled"]


def test_default_icons_and_display_names():
    platforms = [_platform("qq", "", "", built_in=True), _platform("mattermost", "", "", kind="custom")]
    nav = build_platform_nav(platforms, [])
    qq = next(i for i in nav if i.platform_id == "qq")
    assert qq.icon == "🐧"  # 内置兜底图标
    assert qq.display_name == "qq"  # 空展示名回落
    custom = next(i for i in nav if i.platform_id == "mattermost")
    assert custom.icon == "🔌"  # 自定义兜底图标


# --- URL 生成 ---


def test_account_workspace_url_with_and_without_page():
    assert account_workspace_url("feishu", "work") == "/panel/platforms/feishu/accounts/work"
    assert account_workspace_url("feishu", "work", "inbox") == "/panel/platforms/feishu/accounts/work/inbox"
    assert account_workspace_url("qq", "acc_aaaaaaaa", "admin") == "/panel/platforms/qq/accounts/acc_aaaaaaaa/admin"


def test_account_workspace_url_rejects_unknown_page():
    with pytest.raises(ValueError, match="ACCOUNT_PAGES"):
        account_workspace_url("qq", "acc_aaaaaaaa", "nope")


def test_account_workspace_url_escapes_unsafe_segments():
    assert "/../escape" not in account_workspace_url("a/b", "c d")
    assert "%2F" in account_workspace_url("a/b", "c d")  # 斜杠被编码，防路径穿越


def test_account_pages_cover_design_pages():
    for page in ("inbox", "admin", "connection", "diagnosis", "apps", "mentions", "drafts", "dm", "usage"):
        assert page in ACCOUNT_PAGES
    assert all(isinstance(label, str) and label for label in ACCOUNT_PAGES.values())


def test_account_pages_include_workspace_landing_pages():
    """阶段四落地的账号工作区页（overview/connections/diagnostics/config）已登记进 ACCOUNT_PAGES。

    此前这四个页名未登记，platform_pages 只能用本模块的 account_page_url 绕开
    account_workspace_url 的页名校验；登记后两条 URL 路径对它们一致放行。
    """
    for page in ("overview", "connections", "diagnostics", "config"):
        assert page in ACCOUNT_PAGES
        assert account_workspace_url("qq", "acc_aaaaaaaa", page) == (
            f"/panel/platforms/qq/accounts/acc_aaaaaaaa/{page}")


def test_add_account_url_always_available():
    assert add_account_url() == ADD_ACCOUNT_URL == "/panel/platforms/new"
    assert add_account_url("qq") == "/panel/platforms/qq/accounts/new"


def test_platform_home_url():
    assert platform_home_url("qq") == "/panel/platforms/qq"
    assert platform_home_url("x") == "/panel/platforms/x"


# --- render_platform_nav_html ---


def test_render_has_no_script_and_uses_panel_routes():
    platforms, accounts = _basic_nav()
    html = render_platform_nav_html(build_platform_nav(platforms, accounts))
    assert "<script" not in html
    assert "javascript:" not in html
    assert 'href="/panel/platforms/' in html
    assert 'href="/panel/platforms/feishu/accounts/work/inbox"' not in html  # 未传该账号，仅作格式参照


def test_render_structure_and_collapsible_details():
    platforms, accounts = _basic_nav()
    html = render_platform_nav_html(build_platform_nav(platforms, accounts), mobile=True)
    assert '<nav class="tabs platform-nav"' in html
    assert 'data-theme="default"' in html
    assert html.count('<details class="nav-section platform-section"') == 3  # qq/wechat/telegram
    assert "<summary>" in html and "</details>" in html
    # 每个软件都带「账号与连接」首页与「添加账号」
    assert html.count("账号与连接") == 3
    assert "＞ 添加账号" not in html
    assert 'href="' + ADD_ACCOUNT_URL + '"' in html
    assert '</svg><span>添加账号</span>' in html
    assert ADD_ACCOUNT_URL in html
    # 分组标签
    for label in ("工作台", "软件与账号", "其他软件", "工具与扩展"):
        assert f'<summary>{label}</summary>' in html
    # 合成入口链接
    assert f'href="{OVERVIEW_URL}"' in html
    assert f'href="{APPS_URL}"' in html
    assert f'href="{SYSTEM_URL}"' in html


def test_render_active_highlights_and_open_state():
    platforms, accounts = _basic_nav()
    nav = build_platform_nav(platforms, accounts, current_platform="wechat", current_account="acc_cccccccc")
    html = render_platform_nav_html(nav, mobile=True)
    # 当前账号链接带 active + aria-current，所在软件分组默认展开
    assert 'class="tab active" href="/panel/platforms/wechat/accounts/acc_cccccccc"' in html
    assert 'aria-current="page"' in html
    # 当前账号所在软件分组默认展开，其余软件不展开
    assert 'name="platform-nav-group" open' in html
    assert 'class="tab" href="/panel/platforms/qq/accounts/acc_aaaaaaaa"' in html
    assert 'class="tab active" href="/panel/platforms/wechat/accounts/acc_cccccccc"' in html


def test_render_badges_for_status_and_pending():
    platforms, accounts = _basic_nav()
    status_map = {"acc_aaaaaaaa": "online", "acc_cccccccc": "unclaimed"}
    pending_map = {"acc_aaaaaaaa": 3}
    html = render_platform_nav_html(build_platform_nav(platforms, accounts, status_map=status_map, pending_map=pending_map), mobile=True)
    assert '<span class="badge ok">在线</span>' in html  # 在线账号角标
    assert '<span class="badge err">待认领</span>' in html  # 待认领账号角标
    assert '<span class="badge warn" title="待处理事件/问题">3</span>' in html  # 待处理计数
    assert "1 在线" in html or "2 在线" in html  # 平台 summary 的在线计数
    # 离线账号不带角标
    offline = 'href="/panel/platforms/telegram/accounts/acc_dddddddd"'
    assert offline in html
    tg_segment = html.split(offline, 1)[1]
    assert "badge err" not in tg_segment.split("</a>", 1)[0]


def test_render_escapes_display_names():
    platforms = [_platform("evil", "<img src=x onerror=alert(1)>", "🎬", kind="custom")]
    accounts = [_account("evil", "acc_aaaaaaaa", "<script>x</script>")]
    html = render_platform_nav_html(build_platform_nav(platforms, accounts))
    assert "<img src=x" not in html
    assert "<script>x</script>" not in html
    assert "&lt;img src=x" in html or "&lt;script&gt;" in html


def test_render_empty_other_section_keeps_add_account():
    html = render_platform_nav_html(build_platform_nav([], []))
    assert "其他软件" in html
    assert "尚未添加其他软件" in html
    assert ADD_ACCOUNT_URL in html  # 恒在
    assert "<script" not in html


def test_render_theme_attribute_escapes():
    platforms, accounts = _basic_nav()
    html = render_platform_nav_html(build_platform_nav(platforms, accounts), theme='dark"><script>')
    assert "<script" not in html
    assert 'data-theme="dark&quot;&gt;&lt;script&gt;"' in html


# --- resolve_legacy_route ---


@pytest.mark.parametrize("old_key", sorted(LEGACY_ROUTE_MAP))
def test_resolve_legacy_route_table(old_key):
    expected = LEGACY_ROUTE_MAP[old_key]
    assert resolve_legacy_route(old_key) == expected
    # 旧书签形如 /panel?tab=xxx
    assert resolve_legacy_route(f"/panel?tab={old_key}") == expected


def test_legacy_route_map_matches_design_section4():
    # 配置/文件解析/搜索/自动化 → 系统
    assert LEGACY_ROUTE_MAP["config"].startswith(SYSTEM_URL)
    assert LEGACY_ROUTE_MAP["files"].startswith(SYSTEM_URL)
    assert LEGACY_ROUTE_MAP["search"].startswith(SYSTEM_URL)
    assert LEGACY_ROUTE_MAP["automation"].startswith(SYSTEM_URL)
    # 人格（通用人格模板）→ 系统
    assert LEGACY_ROUTE_MAP["persona"].startswith(SYSTEM_URL)
    # 群知识/成员画像/私聊 → 账号会话（旧数据归 QQ 账号选择器）
    for key in ("knowledge", "profiles", "private"):
        assert LEGACY_ROUTE_MAP[key].startswith("/panel/platforms/qq/accounts")
    # 群管理/群昵称/QQ空间 → QQ 账号
    for key in ("admin", "nicknames", "qzone"):
        assert LEGACY_ROUTE_MAP[key].startswith("/panel/platforms/qq/accounts")
    # 插件 → 插件应用；外观/日志/用户状态 → 系统
    assert LEGACY_ROUTE_MAP["plugins"] == APPS_URL
    assert LEGACY_ROUTE_MAP["appearance"].startswith(SYSTEM_URL)
    assert LEGACY_ROUTE_MAP["logs"].startswith(SYSTEM_URL)
    assert LEGACY_ROUTE_MAP["account"].startswith(SYSTEM_URL)


def test_resolve_legacy_route_unknown_falls_back_to_panel():
    assert resolve_legacy_route("/panel?tab=nope") == "/panel"
    assert resolve_legacy_route("/some/where/else") == "/panel"
    assert resolve_legacy_route("") == "/panel"
    assert resolve_legacy_route(None) == "/panel"


def test_desktop_uses_grouped_links_and_active_account_hierarchy():
    platforms, accounts = _basic_nav()
    nav = build_platform_nav(platforms, accounts, current_platform="qq", current_account="acc_aaaaaaaa")
    html = render_platform_nav_html(nav)
    assert '<details' not in html
    assert '<ul class="account-nav" aria-label="QQ账号">' in html
    assert 'href="/panel/platforms/qq/accounts/acc_aaaaaaaa" aria-current="page"' in html
    assert 'href="/panel/platforms/wechat/accounts/acc_cccccccc"' not in html
    assert '/panel?tab=appearance' in html


@pytest.mark.parametrize(("path", "expected"), [
    ("/panel/apps/demo/upgrade/confirm", "upgrade"),
    ("/panel/apps/upgrade", "app-detail"),
    ("/panel/apps/install", "apps"),
    ("/panel/platforms/qq/accounts/acc_aaaaaaaa/connections/new", "connection-new"),
])
def test_heading_identity_follows_routes_not_user_names(path, expected):
    from src.services.webui_render.workspace_style import workspace_page_kind

    assert workspace_page_kind(path) == expected
