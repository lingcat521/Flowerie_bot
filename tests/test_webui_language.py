"""L2 语言与地区抽屉（§5.4 卡 L2 / §5.1）端到端测试。

契约源：docs/3.1 计划书 §5.1（入口与硬约束）+ §5.4-L2（抽屉与即时切换）。

覆盖：
- 抽屉渲染：外观页正文、主题表单之前；复用 .group/.row/.btn/原生 select
- A 选日语 / B 选英语 → 各见各的语言（subject 命名空间隔离）
- 切回自动 → 按 Accept-Language 协商；刷新（新请求）与重新登录（token 重发）后仍生效
- 无 JS：纯 POST 表单 → 303 + 展开抽屉（TestClient 不启用 JS）
- 语言保存不改背景/玻璃/上传文件（bg_*/panel_* 外观键不被动）
- 旧全局键 fallback（无 subject 的旧库仍可读）+ 校验失败就地提示

全部本机构造数据（内存 / 临时 SQLite），无真机、无真网络。[FIXTURE]
"""

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer

NOW = 1_700_000_000.0


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离系统语言（协商回退链终点固定 zh-CN）+ 临时库的 WebUIServer。"""
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.setenv(var, "C")
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-lang-key")
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(config, repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(config, config_service, data_dir=str(tmp_path / "webui"))
    return {
        "server": server,
        "app": server.build_app(),
        "repo": repo,
        "tmp": tmp_path,
        "config_service": config_service,
    }


@pytest.fixture
async def client(env):
    async with TestClient(TestServer(env["app"])) as c:
        yield c


def _auth(env, token=None):
    return {"Authorization": "Bearer " + (token or env["token"])}


@pytest.fixture
def token(env):
    return env["server"]._issue_token()


def _drawer_open(body: str) -> bool:
    return '<details class="group language-region" open>' in body


async def _get_appearance(client, env, token, accept=None):
    headers = _auth(env, token)
    if accept:
        headers["Accept-Language"] = accept
    resp = await client.get("/panel?tab=appearance", headers=headers)
    assert resp.status == 200
    return await resp.text()


# --- 抽屉渲染（位置/组件/选项表） ---


async def test_drawer_renders_before_theme_form(client, env, token):
    body = await _get_appearance(client, env, token)
    assert "语言与地区" in body  # 抽屉标题（宿主默认语言）
    assert body.index("语言与地区") < body.index("<legend>主题</legend>")  # 主题表单之前
    assert '<form method="post" action="/panel/appearance/language">' in body  # 独立表单
    assert '<select name="ui_lang" id="ui-lang" aria-describedby="ui-lang-hint">' in body
    assert '<select name="ui_timezone" id="ui-timezone" aria-describedby="ui-timezone-hint">' in body
    assert 'value="auto"' in body  # 首项「自动」
    # §5.2 语言本名选项（抽查）
    for label in ("简体中文", "English", "日本語", "繁體中文", "العربية", "हिन्दी", "Nederlands"):
        assert f">{label}</option>" in body
    assert 'value="Asia/Shanghai"' in body and 'value="UTC"' in body  # IANA 子集
    assert '<button type="submit" class="btn">应用语言设置</button>' in body


async def test_drawer_shows_current_effective_locale_and_time(client, env, token):
    body = await _get_appearance(client, env, token)
    assert "当前生效语言：简体中文（zh-CN）" in body
    assert "当前生效时区：" in body and "本地时间示例：" in body


# --- 登录前：无会话页面按 Accept-Language 协商 ---


async def test_login_page_lang_follows_accept_language(client):
    for header, want, direction in (
        ("ja-JP", "ja-JP", "ltr"),
        ("en-US", "en-US", "ltr"),
        ("zh-TW", "zh-TW", "ltr"),
        ("ar", "ar", "rtl"),
    ):
        resp = await client.get("/panel", headers={"Accept-Language": header})
        body = await resp.text()
        assert f'<html lang="{want}" dir="{direction}">' in body, header


async def test_register_page_lang_follows_accept_language(client, env):
    resp = await client.get("/panel/register", headers={"Accept-Language": "en-US"})
    body = await resp.text()
    assert '<html lang="en-US" dir="ltr">' in body


# --- 即时切换 + 双用户隔离（必须证明 A/B） ---


async def test_save_language_switches_drawer_immediately(client, env, token):
    resp = await client.post(
        "/panel/appearance/language", data={"ui_lang": "ja-JP", "ui_timezone": "auto"}, headers=_auth(env, token)
    )
    assert resp.status == 200  # 跟随 303 后的返回页
    body = await resp.text()
    assert "言語と地域" in body  # 返回页抽屉立即改用日语
    assert "言語設定を適用" in body  # 按钮文案
    assert '<html lang="ja-JP" dir="ltr">' in body  # 壳层 lang 同步
    assert "言語を ja-JP に切り替えました" in body  # 成功提示（目标语言）


async def test_two_users_keep_own_language(client, env, token):
    auth = _auth(env, token)
    await client.post("/panel/appearance/language", data={"ui_lang": "ja-JP", "ui_timezone": "auto"}, headers=auth)
    # B（另一 subject）：无自己的偏好 → 跟随请求头；再选英语
    env["server"]._effective_credentials = lambda: ("user-b", "x")
    body = await _get_appearance(client, env, token, accept="zh-CN")
    assert "语言与地区" in body  # B 未选过 → 协商出简中
    await client.post("/panel/appearance/language", data={"ui_lang": "en-US", "ui_timezone": "auto"}, headers=auth)
    body_b = await _get_appearance(client, env, token, accept="zh-CN")
    assert "Language &amp; Region" in body_b  # B 选英语后见英语（手动选择压过请求头）
    assert "Interface language" in body_b
    # A 切回仍是日语（互不串扰）
    env["server"]._effective_credentials = lambda: ("admin", "x")
    body_a = await _get_appearance(client, env, token, accept="zh-CN")
    assert "言語と地域" in body_a
    assert "Language" not in body_a.split("言語と地域")[1]
    # 存储层落盘分离
    prefs = dict(env["repo"].list_prefs())
    assert prefs["subj::admin::lang"] == "ja-JP"
    assert prefs["subj::user-b::lang"] == "en-US"


# --- 自动模式：按请求协商，刷新与重新登录后仍生效 ---


async def test_auto_negotiates_per_request(client, env, token):
    await client.post(
        "/panel/appearance/language", data={"ui_lang": "auto", "ui_timezone": "auto"}, headers=_auth(env, token)
    )
    body_ja = await _get_appearance(client, env, token, accept="ja-JP")
    assert "言語と地域" in body_ja  # 保持进程运行，切回自动后按请求协商
    body_en = await _get_appearance(client, env, token, accept="en-US")
    assert "Language &amp; Region" in body_en


async def test_manual_choice_survives_relogin(client, env):
    """重新登录（token 重发）后手动选择仍生效（偏好随用户持久化，不随 token）。"""
    env["config_service"].register_user("admin", "relogin-passw0rd")
    old_token = env["server"]._issue_token()
    await client.post(
        "/panel/appearance/language", data={"ui_lang": "en-US", "ui_timezone": "auto"}, headers=_auth(env, old_token)
    )
    # 重新登录：表单 POST 拿到新 cookie 会话
    resp = await client.post(
        "/panel/login", data={"username": "admin", "password": "relogin-passw0rd"}, allow_redirects=False
    )
    assert resp.status == 302
    assert "fb_token" in resp.cookies
    await client.get("/panel")  # 走完重定向，固化 cookie 会话
    resp2 = await client.get("/panel?tab=appearance", headers={"Accept-Language": "zh-CN"})
    body2 = await resp2.text()
    assert "Language &amp; Region" in body2  # 新会话仍见英语（手动选择 > 请求头）
    assert "subj::admin::lang" in dict(env["server"].config_service.repository.list_prefs())
    # 旧 token 同样生效（同一 subject 的两份会话见同一偏好）
    body3 = await _get_appearance(client, env, old_token, accept="zh-CN")
    assert "Language &amp; Region" in body3


# --- 无 JS：纯 POST 表单语义 ---


async def test_no_js_post_returns_see_other_and_opens_drawer(client, env, token):
    resp = await client.post(
        "/panel/appearance/language",
        data={"ui_lang": "zh-TW", "ui_timezone": "auto"},
        headers=_auth(env, token),
        allow_redirects=False,
    )
    assert resp.status == 303  # See Other（PRG：重载不重复提交）
    location = resp.headers["Location"]
    assert location.startswith("/panel?tab=appearance&lang_open=1")
    followed = await client.get(location, headers=_auth(env, token))
    body = await followed.text()
    assert _drawer_open(body)  # 抽屉展开
    assert "語言與地區" in body  # 繁体立即生效
    assert "subj::admin::lang" in dict(env["repo"].list_prefs())


# --- 语言保存不能改背景/玻璃/上传文件 ---


async def test_language_save_leaves_appearance_prefs_untouched(client, env, token):
    server, repo = env["server"], env["repo"]
    server._set_pref("theme", "ocean")
    server._set_pref("bg_color__ocean", "#0A1A2F")
    server._set_pref("panel_style", "glass")
    server._set_pref("panel_opacity", "80")
    server._set_pref("bg_image", "background.png")
    server._set_pref("bg_image_opacity", "60")
    before = {k: v for k, v in repo.list_prefs()}
    await client.post(
        "/panel/appearance/language",
        data={"ui_lang": "ja-JP", "ui_timezone": "Asia/Shanghai"},
        headers=_auth(env, token),
    )
    after = dict(repo.list_prefs())
    for key, value in before.items():
        assert after.get(key) == value, key  # 已有外观键一律不变
    assert after["subj::admin::lang"] == "ja-JP"
    assert after["subj::admin::timezone"] == "Asia/Shanghai"
    assert not any(
        k.startswith("subj::admin::bg_") or k.startswith("subj::admin::panel_") for k in after
    )  # 用户命名空间内只有语言/时区键
    # 渲染层外观未受影响（玻璃/主题/背景色仍读全局）
    appearance = server._panel_appearance(subject="admin")
    assert appearance["theme"] == "ocean" and appearance["glass"] is True
    assert appearance["bg_color"] == "#0A1A2F"


# --- 校验失败：就地提示、不落盘 ---


async def test_invalid_language_rejected_in_place(client, env, token):
    resp = await client.post(
        "/panel/appearance/language",
        data={"ui_lang": "klingon", "ui_timezone": "auto"},
        headers=_auth(env, token),
        allow_redirects=False,
    )
    assert resp.status == 303
    location = resp.headers["Location"]
    assert "err=1" in location and "lang_open=1" in location
    assert not any(k.startswith("subj::admin::lang") for k, _ in env["repo"].list_prefs())
    followed = await client.get(location, headers=_auth(env, token))
    body = await followed.text()
    assert "语言无效" in body and _drawer_open(body)  # 就地错误提示并展开抽屉


async def test_invalid_timezone_rejected_and_language_not_saved(client, env, token):
    resp = await client.post(
        "/panel/appearance/language",
        data={"ui_lang": "en-US", "ui_timezone": "Mars/Phobos"},
        headers=_auth(env, token),
        allow_redirects=False,
    )
    assert resp.status == 303 and "err=1" in resp.headers["Location"]
    assert "语言无效" not in resp.headers["Location"]  # 只有时区报错
    prefs = dict(env["repo"].list_prefs())
    assert "subj::admin::lang" not in prefs  # 原子：时区失败时语言也不落盘


# --- 旧全局键 fallback（无 subject 的旧库仍可读） ---


async def test_legacy_global_lang_key_fallback(client, env, token):
    env["repo"].set_pref("lang", "en-US")  # 旧库：无 subject 维度的全局键
    body = await _get_appearance(client, env, token, accept="zh-CN")
    assert "Language &amp; Region" in body  # 手动选择优先于请求头，旧键读到
    env["server"]._set_pref("lang", "ja-JP", subject="admin")  # subject 命名空间覆盖旧键
    body2 = await _get_appearance(client, env, token, accept="zh-CN")
    assert "言語と地域" in body2


# --- 时区选择 ---


async def test_timezone_selection_shows_effective_zone(client, env, token):
    resp = await client.post(
        "/panel/appearance/language",
        data={"ui_lang": "auto", "ui_timezone": "Asia/Shanghai"},
        headers=_auth(env, token),
    )
    assert resp.status == 200
    body = await _get_appearance(client, env, token)
    assert "当前生效时区：Asia/Shanghai" in body
    assert '<option value="Asia/Shanghai" selected>' in body
