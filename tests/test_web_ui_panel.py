"""Web UI 无 JS 面板测试：全量配置表单 / 分组保存 / 主题 / 背景颜色/图片 / 图片安全。

覆盖任务要求：
- 全部配置变量出现在 Web UI
- bool（未勾选=false）、int、string、secret、textarea 保存
- .env 持久化（保存后真实写入）
- 非法值拒绝且 .env 不变
- 主题切换 / 自定义颜色 / 恢复默认
- 图片上传校验（合法/非法/超大/路径穿越）+ 删除 + 持久化
"""
import io
import json
import os
import re
import tempfile
from contextlib import contextmanager

from aiohttp import web

from src.repositories.env_store import EnvFileStore
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import MAX_UPLOAD_BYTES, WebUIServer
from tests.test_config_service import FakeSettings

PNG_HEAD = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
HTML_BODY = b"<html><body>hi</body></html>"


class FakeMulti(dict):
    """模拟 aiohttp MultiDictProxy：支持同名多值（hidden false + checkbox true）。"""

    def __init__(self, items):
        super().__init__()
        self._items = list(items)

    def keys(self):
        return [k for k, _ in self._items]

    def __contains__(self, k):
        return any(kk == k for kk, _ in self._items)

    def get(self, k, default=None):
        vals = [v for kk, v in self._items if kk == k]
        return vals[-1] if vals else default

    def getall(self, k):
        return [v for kk, v in self._items if kk == k]


class FakeRequest:
    def __init__(self, headers=None, remote="127.0.0.1", body=None, query=None,
                 cookies=None, form=None):
        self.headers = headers or {}
        self.remote = remote
        self.query = query or {}
        self._body = body or {}
        self.cookies = cookies or {}
        # 注意：不能用 `form or {}` —— FakeMulti 继承 dict 但内容在 _items 里，
        # 空 dict 判定为 falsy 会把表单整个丢掉
        self._form = form if form is not None else {}

    async def json(self):
        return self._body

    async def post(self):
        return self._form


def _resp_text(resp):
    t = getattr(resp, "text", None)
    if isinstance(t, str):
        return t
    body = getattr(resp, "body", b"")
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    return str(body or "")


_ACTIVE_REPOS = []


@contextmanager
def _stack_td():
    """同 TemporaryDirectory，但退出前先关闭本次创建的 SQLite 连接。"""
    td = tempfile.TemporaryDirectory()
    try:
        yield td.name
    finally:
        for repo in _ACTIVE_REPOS:
            try:
                repo.close()
            except Exception:  # noqa: BLE001 - 清理路径不抛
                pass
        _ACTIVE_REPOS.clear()
        td.cleanup()


def _make_stack(tmp):
    repo = SettingsRepository(os.path.join(tmp, "settings.db"))
    _ACTIVE_REPOS.append(repo)
    config = FakeSettings(DEEPSEEK_API_KEY="sk-secret-key-1234567890")
    config.WEB_UI_USERNAME = "admin"
    config.WEB_UI_PASSWORD = "secret123"
    config.WEB_UI_TOKEN_TTL_SECONDS = 3600
    svc = ConfigService(config, repo, env_path=os.path.join(tmp, ".env"))
    server = WebUIServer(config, svc, data_dir=os.path.join(tmp, "webui"))
    return config, repo, svc, server


async def _login(server):
    resp = await server._handle_panel_login(FakeRequest(form={"username": "admin", "password": "secret123"}))
    assert resp.status == 302
    return resp.cookies.get("fb_token").value


# ---------- 全量配置出现在面板 ----------
async def test_panel_contains_all_config_keys():
    with _stack_td() as td:
        _, _, svc, server = _make_stack(td)
        cookie = await _login(server)
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}))
        text = _resp_text(resp)
        for key in ConfigService.SCHEMA.keys():
            if key == "MCP_SERVERS":
                continue  # 渲染为专用编辑器（卡片），由 test_mcp_editor_renders_in_config_page 覆盖
            if ConfigService.SCHEMA[key][0] in ("Persona", "Knowledge", "Plugin"):
                continue  # 人格/知识/插件分类已移到各自专属页区块
            if ConfigService.SCHEMA[key][0] == "Automation":
                continue  # v2.16.0：自动化键移到「自动化」tab（同 Persona/Plugin 模式）
            if ConfigService.SCHEMA[key][0] == "FileParse":
                continue  # 文件解析独立为「文件解析」tab（/panel?tab=files）
            if key.startswith("BLOSSOM_MEMORY_") and key != "BLOSSOM_MEMORY_ENABLED":
                continue  # 花语记忆子键：总开关 OFF 时按设计门控隐藏（见 test_webui_blossom）
            assert f'name="{key}"' in text, f"面板缺少配置项 {key}"
        # 人格/知识配置项不在配置页（已移走）
        for key in ("PERSONA_DEFAULT", "MEME_LEARNING_ENABLED"):
            assert f'name="{key}"' not in text, f"配置页不应再出现 {key}"
        for key in ("AI_QZONE_ENABLED", "AI_ADMIN_ENABLED", "QZONE_ENABLED"):
            assert f'name="{key}"' not in text, f"配置页不应再出现自动化键 {key}"
        assert "保存本组" in text  # 分组保存按钮


async def test_panel_secret_masked():
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}))
        text = _resp_text(resp)
        assert "sk-secret-key-1234567890" not in text  # 明文不泄漏
        assert "sk-s****7890" in text  # 掩码


async def test_panel_group_save_writes_env_and_db():
    with _stack_td() as td:
        _, repo, svc, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("BOT_NICKNAME", "小璃"),
            ("MAX_REPLY_LENGTH", "77"),
            ("ONLY_REPLY_WHEN_AT", "false"),
            ("ONLY_REPLY_WHEN_AT", "true"),  # checkbox 勾选 → 取最后值
        ])
        resp = await server._handle_panel_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert svc.config.BOT_NICKNAME == "小璃"
        assert svc.config.MAX_REPLY_LENGTH == 77
        assert svc.config.ONLY_REPLY_WHEN_AT is True
        assert repo.get_config("MAX_REPLY_LENGTH") == "77"
        env_vals = EnvFileStore(os.path.join(td, ".env")).read_values()
        assert env_vals["MAX_REPLY_LENGTH"] == "77"
        assert env_vals["BOT_NICKNAME"] == "小璃"
        assert env_vals["ONLY_REPLY_WHEN_AT"] == "true"


async def test_panel_checkbox_unchecked_is_false():
    with _stack_td() as td:
        _, _, svc, server = _make_stack(td)
        cookie = await _login(server)
        # 未勾选 → 只提交 hidden false
        form = FakeMulti([("ONLY_REPLY_WHEN_AT", "false")])
        await server._handle_panel_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert svc.config.ONLY_REPLY_WHEN_AT is False
        with open(os.path.join(td, ".env"), encoding="utf-8") as fh:
            env_text_check = fh.read()
        assert env_text_check.split("ONLY_REPLY_WHEN_AT=")[1].split("\n")[0] == "false"


async def test_panel_invalid_rejected_env_untouched():
    with _stack_td() as td:
        with open(os.path.join(td, ".env"), "w", encoding="utf-8") as f:
            f.write("MAX_REPLY_LENGTH=40\n")
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("MAX_REPLY_LENGTH", "abc"), ("BOT_NICKNAME", "新昵称")])
        resp = await server._handle_panel_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))
        with open(os.path.join(td, ".env"), encoding="utf-8") as fh:
            env_text = fh.read()
        assert "MAX_REPLY_LENGTH=40" in env_text  # .env 未动
        assert "新昵称" not in env_text


# ---------- 主题 / 背景 ----------
async def test_appearance_theme_save_and_render():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "sakura"), ("color_for_theme", "sakura"), ("bg_color_input", "#ff7eb3"),
                          ("bg_image_opacity", "70"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert repo.get_pref("theme") == "sakura"
        assert repo.get_pref("bg_color__sakura") == "#FF7EB3"  # 归一化大写，按主题隔离
        assert repo.get_pref("bg_image_opacity") == "70"
        # 渲染：body class + 选中态 + 颜色
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text = _resp_text(resp2)
        assert 'class="theme-sakura"' in text
        assert 'value="sakura" checked' in text
        assert "background-color: #FF7EB3" in text


async def test_panel_opacity_saves_and_renders():
    """面板透明度设置应持久化并给 body 注入具体 --panel-bg，让卡片透出背景。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "sakura"), ("color_for_theme", "sakura"), ("bg_color", ""),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center"),
                          ("panel_opacity", "40")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert repo.get_pref("panel_opacity") == "40"
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text = _resp_text(resp2)
        assert 'style="--panel-bg:rgba(255,255,255,0.40)"' in text  # sakura rgb 白 + 40%
        assert 'name="panel_opacity"' in text  # 滑块存在
        assert 'value="40"' in text


async def test_panel_style_glass_toggle():
    """卡片效果：选液态玻璃加入 body.pglass（磨砂）；纯透明则不加。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        # 纯透明（默认 clear）→ body 无 pglass
        form = FakeMulti([("theme", "sakura"), ("panel_style", "clear"),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert repo.get_pref("panel_style") == "clear"
        r1 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        assert 'class="theme-sakura"' in _resp_text(r1)
        assert " pglass" not in _resp_text(r1)
        # 液态玻璃 → body 加 pglass + radio 选中玻璃
        form2 = FakeMulti([("theme", "sakura"), ("panel_style", "glass"),
                           ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form2))
        assert repo.get_pref("panel_style") == "glass"
        r2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text2 = _resp_text(r2)
        assert 'class="theme-sakura pglass"' in text2
        assert 'value="glass" checked' in text2


async def test_panel_navigation_opaque_over_background():
    """桌面侧栏和手机导航使用不透明的主题背景。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={}))
        text = _resp_text(resp)
        # 样式已改为外链真实文件（static/panel.css），规则本体在 CSS 里
        assert "/panel/static/panel.css?v=" in text
        from src.services.webui_render.theme import PANEL_CSS as _CSS
        for selector in (".desktop-sidebar", ".mobile-header"):
            assert selector in text or selector[1:] in text
            assert re.search(rf"{re.escape(selector)}\s*{{[^}}]*background:var\(--ui-bg\)", _CSS)


async def test_sakura_theme_default_light_pink_background():
    """Sakura 主题默认背景应为明亮浅粉 #FDEEF3（不设自定义颜色时）。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        # 只选 sakura，不设背景颜色
        form = FakeMulti([("theme", "sakura"), ("bg_color", ""),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert repo.get_pref("theme") == "sakura"
        # 渲染：无自定义颜色时用主题默认浅粉
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text = _resp_text(resp2)
        assert "background-color: #FDEEF3" in text
        assert 'class="theme-sakura"' in text


async def test_dark_themed_black_and_stale_color_cleared():
    """深色主题无自定义背景 = 黑色；且保存（文本留空）会清掉以前残留的浅色。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        # 模拟历史残留：深色主题被存过浅色
        repo.set_pref("theme", "dark")
        repo.set_pref("bg_color__dark", "#F4F6FB")
        # 深色主题下保存、背景颜色文本留空 → 用主题默认黑，残留被清除
        form = FakeMulti([("theme", "dark"), ("bg_color_input", ""),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert repo.get_pref("bg_color__dark") in (None, "")
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text = _resp_text(resp2)
        assert "background-color: #0C0E14" in text  # 深色主题背景为黑


async def test_background_color_uses_text_input_only():
    """背景颜色只认文本输入框；外观页不再有 type=color 取色器，只留色块预览 + 留空文本。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        repo = server.config_service.repository
        form = FakeMulti([("theme", "sakura"), ("bg_color_input", "#FDEEF3"),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert repo.get_pref("bg_color__sakura") == "#FDEEF3"
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        text = _resp_text(resp)
        assert 'name="bg_color_input"' in text
        assert 'class="color-swatch"' in text
        assert 'type="color"' not in text  # 取色器已改为色块预览


async def test_appearance_custom_rgb_input():
    """手动输入 RGB（253,238,243）应归一化为 #FDEEF3 并持久化。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "default"), ("color_for_theme", "default"), ("bg_color_input", "253,238,243"),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert repo.get_pref("bg_color__default") == "#FDEEF3"
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        assert "background-color: #FDEEF3" in _resp_text(resp2)


async def test_appearance_invalid_rgb_input_rejected():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "default"), ("color_for_theme", "default"), ("bg_color_input", "999,238,243"),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))
        assert repo.get_pref("bg_color__default") is None  # 未保存


async def test_config_category_navigation():
    """配置页分类导航：点 MCP 只显示 MCP，保存后回到原分类。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        # 默认"全部"：含分类导航 + 全部配置键
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={}))
        text = _resp_text(resp)
        # v2.19.x：默认入口直接渲染「全部」配置，不再提供「全部」这个链接；
        # 分类入口统一是 <a class="cat" href="/panel?cat=...">
        assert 'name="DEEPSEEK_MODEL"' in text, "默认入口应直接展示配置项"
        # v2.19.x：默认入口直接渲染「按分类折叠的分组表单」（原生 details），
        # 分类索引只在 cat=advanced 或未知分类时出现。
        assert 'class="cfg-group"' in text, "配置应以可折叠分组呈现"
        assert '<summary class="cfg-summary"' in text, "分组标题可点击折叠"
        # 只看 MCP 分类
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"cat": "MCP"}))
        text2 = _resp_text(resp2)
        # v2.19.x：分类直接渲染该组表单（不再有 cat active 标记）
        assert 'name="MCP_ENABLED"' in text2
        assert 'name="BOT_NICKNAME"' not in text2  # 别类不显示
        assert 'action="/panel/save?cat=MCP"' in text2  # 保存回 MCP


async def test_appearance_persists_across_restart():
    """主题/颜色存 settings.db：新 WebUIServer（模拟重启）仍读到。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "ocean"), ("color_for_theme", "ocean"), ("bg_color_input", "#0ea5e9"),
                          ("bg_image_opacity", "50"), ("bg_size", "contain"), ("bg_position", "top")])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        # 模拟重启：同 settings.db + 同 data 目录的新 server
        repo2 = SettingsRepository(os.path.join(td, "settings.db"))
        config2 = FakeSettings()
        config2.WEB_UI_USERNAME = "admin"
        config2.WEB_UI_PASSWORD = "secret123"
        server2 = WebUIServer(config2, ConfigService(config2, repo2), data_dir=os.path.join(td, "webui"))
        cookie2 = await _login(server2)
        resp = await server2._handle_panel(FakeRequest(cookies={"fb_token": cookie2}, query={"tab": "appearance"}))
        text = _resp_text(resp)
        assert 'class="theme-ocean"' in text
        assert "background-color: #0EA5E9" in text
        repo2.close()


async def test_appearance_invalid_color_rejected():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "sakura"), ("color_for_theme", "sakura"), ("bg_color_input", "not-a-color"),
                          ("bg_image_opacity", "100"), ("bg_size", "cover"), ("bg_position", "center")])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))
        assert repo.get_pref("bg_color__sakura") is None  # 未保存


async def test_appearance_restore_default():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([("theme", "amoled"), ("color_for_theme", "amoled"), ("bg_color_input", "#000000"),
                          ("bg_image_opacity", "10"), ("bg_size", "contain"), ("bg_position", "bottom")])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        resp = await server._handle_panel_appearance_restore(FakeRequest(cookies={"fb_token": cookie}))
        assert resp.status == 302
        assert repo.get_pref("theme") == "default"
        assert repo.get_pref("bg_color__amoled") in (None, "")
        assert repo.get_pref("bg_image_opacity") == "100"
        # v2.19.x：外观改为「按设备裁剪」结构（desktop/mobile 各自 mode + focus），
        # 旧的单一 bg_size 不再写入；恢复默认后裁剪配置应被清空。
        assert not repo.get_pref("bg_size") or repo.get_pref("bg_size") == "cover"
        assert not repo.get_pref("bg_crop_desktop")


# ---------- 背景图片上传与安全 ----------
def _file_field(data: bytes, filename: str = "bg.png"):
    """构造 multipart 文件字段；兼容不同 aiohttp 版本（3.13+ 需要 headers 参数）。"""
    try:
        return web.FileField("bg_image", filename, io.BytesIO(data), "image/png", headers={})
    except TypeError:
        return web.FileField("bg_image", filename, io.BytesIO(data), "image/png")


async def test_upload_valid_png():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "80"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(PNG_HEAD)),
        ])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err" not in str(resp.headers.get("Location", ""))
        saved = os.path.join(td, "webui", "background", "background.png")
        assert os.path.isfile(saved)
        assert repo.get_pref("bg_image") == "background.png"
        # 渲染时引用图片 URL
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"tab": "appearance"}))
        assert "/panel/background" in _resp_text(resp2)


async def test_upload_rejects_html():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(HTML_BODY, "evil.html")),
        ])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))
        assert repo.get_pref("bg_image") in (None, "")
        assert not os.path.exists(os.path.join(td, "webui", "background", "background.html"))


async def test_upload_rejects_oversize():
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        big = PNG_HEAD + b"\x00" * (MAX_UPLOAD_BYTES + 1)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(big, "big.png")),
        ])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))


async def test_upload_rejects_wrong_extension():
    """扩展名合法但内容是脚本 → 拒绝（魔数校验，不信扩展名）。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(b"#!/bin/sh\nrm -rf /\n", "script.png")),
        ])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err=1" in str(resp.headers.get("Location", ""))


async def test_upload_path_traversal_contained():
    """用户文件名（含 ../）绝不用于落盘：固定文件名保存在 background/ 内。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(PNG_HEAD, "../../../evil.png")),
        ])
        resp = await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert resp.status == 302
        assert "err" not in str(resp.headers.get("Location", ""))
        # 文件只出现在持久化目录内，且是固定文件名
        assert os.path.isfile(os.path.join(td, "webui", "background", "background.png"))
        assert not os.path.exists(os.path.join(td, "evil.png"))
        assert not os.path.exists(os.path.join(td, "webui", "evil.png"))
        for _root, _dirs, files in os.walk(td):
            for f in files:
                assert not f.startswith("evil")


async def test_serve_background_image():
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(PNG_HEAD, "bg.png")),
        ])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        resp = await server._handle_panel_background(FakeRequest(cookies={"fb_token": cookie}))
        assert resp.status == 200
        assert resp.content_type == "image/png"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        # 未认证 → 403
        resp2 = await server._handle_panel_background(FakeRequest())
        assert resp2.status == 403


async def test_delete_background_image():
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(PNG_HEAD, "bg.png")),
        ])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        assert os.path.isfile(os.path.join(td, "webui", "background", "background.png"))
        resp = await server._handle_panel_appearance_delete_image(FakeRequest(cookies={"fb_token": cookie}))
        assert resp.status == 302
        assert repo.get_pref("bg_image") == ""
        assert not os.path.exists(os.path.join(td, "webui", "background", "background.png"))


async def test_background_image_survives_restart():
    """图片落盘持久化：新 server 实例（模拟重启）仍能读取/服务。"""
    with _stack_td() as td:
        _, _, _, server = _make_stack(td)
        cookie = await _login(server)
        form = FakeMulti([
            ("theme", "default"), ("bg_color", "#1e2229"), ("bg_image_opacity", "100"),
            ("bg_size", "cover"), ("bg_position", "center"),
            ("bg_image", _file_field(PNG_HEAD, "bg.png")),
        ])
        await server._handle_panel_appearance_save(FakeRequest(cookies={"fb_token": cookie}, form=form))
        # 新 server
        repo2 = SettingsRepository(os.path.join(td, "settings.db"))
        config2 = FakeSettings()
        config2.WEB_UI_USERNAME = "admin"
        config2.WEB_UI_PASSWORD = "secret123"
        server2 = WebUIServer(config2, ConfigService(config2, repo2), data_dir=os.path.join(td, "webui"))
        cookie2 = await _login(server2)
        resp = await server2._handle_panel_background(FakeRequest(cookies={"fb_token": cookie2}))
        assert resp.status == 200
        assert resp.content_type == "image/png"
        repo2.close()


async def test_mcp_card_toggle_and_edit_link():
    """MCP 卡片：停用/启用切换；编辑链接进入编辑表单。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        repo.set_config("MCP_SERVERS", json.dumps(
            [{"name": "mt", "url": "http://127.0.0.1:8787/mcp", "allowed_tools": "web_search", "timeout": 60, "enabled": True}]))
        # 停用
        await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie},
                                                        form=FakeMulti([("mcp_action", "toggle"), ("mcp_index", "0")])))
        assert json.loads(repo.get_config("MCP_SERVERS"))[0]["enabled"] is False
        # 启用
        await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie},
                                                        form=FakeMulti([("mcp_action", "toggle"), ("mcp_index", "0")])))
        assert json.loads(repo.get_config("MCP_SERVERS"))[0]["enabled"] is True
        # 卡片渲染含按钮 + 编辑链接
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"cat": "MCP"}))
        text = _resp_text(resp)
        assert "mcp-card" in text
        assert 'value="toggle"' in text and 'value="test"' in text and 'value="delete"' in text
        # 编辑链接渲染编辑表单
        resp2 = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"cat": "MCP", "edit": "0"}))
        text2 = _resp_text(resp2)
        assert 'name="mcp_url"' in text2 and 'value="http://127.0.0.1:8787/mcp"' in text2


async def test_mcp_server_editor_add_delete():
    """MCP server 结构化编辑器：添加/编辑/删除，服务端组装 MCP_SERVERS JSON。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        # 添加
        form = FakeMulti([("mcp_action", "add"), ("mcp_index", ""), ("mcp_name", "github"),
                          ("mcp_url", "https://example.org/mcp"), ("mcp_tools", "web_search"),
                          ("mcp_timeout", "60"), ("mcp_enabled", "1")])
        await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie}, form=form))
        servers = json.loads(repo.get_config("MCP_SERVERS"))
        assert len(servers) == 1 and servers[0]["name"] == "github" and servers[0]["enabled"] is True
        # 编辑 index0（禁用）
        form2 = FakeMulti([("mcp_action", "save"), ("mcp_index", "0"), ("mcp_name", "github"),
                           ("mcp_url", "https://example.org/mcp"), ("mcp_tools", "web_search"),
                           ("mcp_timeout", "30"), ("mcp_enabled", "")])
        await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie}, form=form2))
        s2 = json.loads(repo.get_config("MCP_SERVERS"))
        assert s2[0]["timeout"] == 30 and s2[0]["enabled"] is False
        # 重名拒绝
        form3 = FakeMulti([("mcp_action", "add"), ("mcp_index", ""), ("mcp_name", "github"),
                           ("mcp_url", "https://other.example/mcp"), ("mcp_tools", ""), ("mcp_timeout", "15"), ("mcp_enabled", "1")])
        r3 = await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie}, form=form3))
        assert "err=1" in r3.headers.get("Location", "")
        # 删除
        form4 = FakeMulti([("mcp_action", "delete"), ("mcp_index", "0")])
        await server._handle_panel_mcp_edit(FakeRequest(cookies={"fb_token": cookie}, form=form4))
        assert json.loads(repo.get_config("MCP_SERVERS") or "[]") == []


async def test_mcp_editor_renders_in_config_page():
    """MCP 分类不再渲染成 textarea，而渲染卡片式编辑器（含卡片与添加表单）。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        # seed 一个 server 让卡片（启停/测试/编辑/删除）渲染出来
        repo.set_config("MCP_SERVERS", json.dumps(
            [{"name": "mt", "url": "http://127.0.0.1:8787/mcp", "allowed_tools": "web_search", "timeout": 60, "enabled": True}]))
        resp = await server._handle_panel(FakeRequest(cookies={"fb_token": cookie}, query={"cat": "MCP"}))
        text = _resp_text(resp)
        assert 'action="/panel/mcp/edit"' in text
        assert 'mcp-card' in text  # 卡片兜底
        assert 'value="toggle"' in text  # 停用/启用
        assert 'value="test"' in text  # 测试
        assert 'value="delete"' in text  # 删除
        assert '编辑' in text
        assert '添加服务器' in text


async def test_old_single_key_form_still_works():
    """兼容旧版单键表单（key/value）。"""
    with _stack_td() as td:
        _, repo, _, server = _make_stack(td)
        cookie = await _login(server)
        resp = await server._handle_panel_save(FakeRequest(
            cookies={"fb_token": cookie}, form=FakeMulti([("key", "MAX_REPLY_LENGTH"), ("value", "55")])))
        assert resp.status == 302
        assert repo.get_config("MAX_REPLY_LENGTH") == "55"
