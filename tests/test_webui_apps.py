"""应用管理 WebUI（3.0 阶段五 wave 8）路由与页面测试。

契约源：3.0.0.txt §6.5「应用管理和作者工具 · 管理页」+ §4 表「插件应用」一级入口，
docs/3.0/design.md §0（绝不 FAKE PASS / 零 JS / 服务端表单）。

覆盖：
- 会话鉴权拦截（GET 与 POST 都核对）
- 应用列表 / 详情 / 升级 / 回退 / 卸载 / 部署范围页
- 页面数据全部来自真实 apps.db（DeploymentEngine + 临时目录真库），断言字段而非整串 HTML
- 升级差异表内容来自真实 build_plan（构造两个版本的样例应用目录并打包上传）
- 两步确认（预览 → 确认切换复选框）、冲突拒绝、错误包拒绝、zip-slip 拒绝
- 卸载页两种确认路径均如实「未就绪」（DeploymentEngine 无卸载 API，不假提交）
- 假数据检查：无数据页面显示「暂无」而非示例填充

全部本机构造数据（内存 / 临时 SQLite / 临时应用目录），无真机、无真网络。[FIXTURE]
"""
import json
import os
import zipfile
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.identity.models import PlatformRecord
from src.plugins.app_deploy import DeploymentEngine
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer
from src.services.webui_render.platform_services import PlatformServices
from src.transport.webui_lifecycle import APP_DEPLOY_ENGINE_KEY, PLATFORM_SERVICES_KEY

APP_ID = "group_journal"
EDITOR_PERMS = ["group_command", "read_group_knowledge", "send_group"]


# ---------- 夹具（镜像 tests/test_app_deploy.py 的 make_app 与 test_webui_platform.py 的三库装配） ----------


def make_app(dest, *, versions=None, editor_perms=None, bindings=None,
             data_version=1, layout_major=1, drop_provides=False, missing=(),
             app_id=APP_ID):
    """在 dest 下生成「花璃群刊」式应用目录（两组件 + 服务绑定）。"""
    versions = versions or {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
    editor_perms = EDITOR_PERMS if editor_perms is None else editor_perms
    bindings = bindings if bindings is not None else [{
        "consumer": "editor_py", "alias": "layout",
        "service": "flowerie.journal.layout", "major": 1, "provider": "layout_ts"}]
    app = {"format": 1, "id": app_id, "version": "1.0.0",
           "entry_component": "editor_py", "components": dict(versions),
           "bindings": bindings}
    if data_version != 1:
        app["data_version"] = data_version
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "flowerie.app.json"), "w", encoding="utf-8") as f:
        json.dump(app, f, ensure_ascii=False)
    for comp in versions:
        if comp in missing:
            continue
        comp_dir = os.path.join(dest, comp)
        os.makedirs(comp_dir, exist_ok=True)
        manifest = {"api_version": "1", "id": comp, "version": versions[comp],
                    "permissions": (editor_perms if comp == "editor_py" else [])}
        with open(os.path.join(comp_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False)
        with open(os.path.join(comp_dir, "main.py"), "w", encoding="utf-8") as f:
            f.write("# component entry\n")
        if comp == "editor_py":
            services = {"requires": [{"service": "flowerie.journal.layout", "major": layout_major}]}
        else:
            provides = [] if drop_provides else [
                {"service": "flowerie.journal.layout", "major": layout_major}]
            services = {"provides": provides}
        with open(os.path.join(comp_dir, "services.json"), "w", encoding="utf-8") as f:
            json.dump(services, f, ensure_ascii=False)
    return dest


def zip_app(app_dir, *, wrapper=False):
    """把应用目录打包成离线 ZIP（wrapper=True 时包一层顶层目录，两种布局都支持）。"""
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for base, _dirs, files in os.walk(app_dir):
            for fname in files:
                full = os.path.join(base, fname)
                arcname = os.path.relpath(full, app_dir)
                if wrapper:
                    arcname = os.path.join(APP_ID, arcname)
                archive.write(full, arcname)
    return buffer.getvalue()


@pytest.fixture
def apps(tmp_path):
    """DeploymentEngine（apps.db 真库）+ WebUI app（注入引擎与三库）。"""
    engine = DeploymentEngine(str(tmp_path / "apps"))
    store_db = str(tmp_path / "config_store.db")
    services = PlatformServices(
        account_repo=AccountRepository(store_db),
        config_store=ConfigStore(store_db),
        credential_service=CredentialService(store_db),
    )
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-apps-key")
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config_service = ConfigService(config, repo, env_path=str(tmp_path / ".env"))
    server = WebUIServer(config, config_service, data_dir=str(tmp_path / "webui"))
    app = server.build_app()
    app[PLATFORM_SERVICES_KEY] = services
    app[APP_DEPLOY_ENGINE_KEY] = engine
    services.account_repo.upsert_platform(PlatformRecord(
        platform_id="qq", display_name="QQ", icon="🐧", kind="onebot", built_in=True))
    bundle = {"engine": engine, "app": app, "token": server._issue_token(), "tmp": tmp_path}
    try:
        yield bundle
    finally:
        repo.close()
        engine.close()


@pytest.fixture
async def client(apps):
    async with TestClient(TestServer(apps["app"])) as http:
        yield ClientBundle(http, apps)


class ClientBundle(dict):
    """同时暴露 TestClient 方法（get/post）与注入数据的字典（engine/token/tmp）。"""

    def __init__(self, http_client, base):
        super().__init__(base)
        object.__setattr__(self, "_http", http_client)

    def __getattr__(self, name):
        return getattr(self._http, name)

    def get(self, *args, **kwargs):
        return self._http.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return self._http.post(*args, **kwargs)


def auth(bundle):
    return {"Authorization": "Bearer " + bundle["token"]}


def install_version(engine, app_dir):
    """经真实引擎 API 安装并激活（页面数据的前置状态）。"""
    plan = engine.build_plan(app_dir)
    assert plan.ok, [str(conflict) for conflict in plan.conflicts]
    candidate = engine.prepare_switch(plan)
    return engine.activate(plan, candidate)


async def upload_package(client, payload, *, filename="group_journal.zip", target_app=""):
    """multipart 上传离线包；target_app 非空时附带表单 app_id（升级页来源）。"""
    form = FormData()
    form.add_field("package", payload, filename=filename, content_type="application/zip")
    if target_app:
        form.add_field("app_id", target_app)
    return await client.post("/panel/apps/install", data=form, headers=auth(client),
                             allow_redirects=False)


def staging_token(response) -> str:
    location = response.headers["Location"]
    assert location.startswith(f"/panel/apps/{APP_ID}/upgrade?staging="), location
    return parse_qs(urlparse(location).query)["staging"][0]


# --- 会话鉴权拦截（GET 与 POST 都核对） ---


async def test_unauthenticated_get_redirects_to_login(client):
    response = await client.get("/panel/apps", allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "/panel"


async def test_unauthenticated_post_redirects_to_login(client):
    form = FormData()
    form.add_field("package", b"fake", filename="x.zip", content_type="application/zip")
    response = await client.post("/panel/apps/install", data=form, allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "/panel"


async def test_unauthenticated_subpage_redirects_to_login(client):
    for url in (f"/panel/apps/{APP_ID}", f"/panel/apps/{APP_ID}/upgrade",
                f"/panel/apps/{APP_ID}/uninstall", f"/panel/apps/{APP_ID}/scope"):
        response = await client.get(url, allow_redirects=False)
        assert response.status == 302, url


# --- 应用列表页 ---


async def test_list_page_empty_is_honest(client):
    response = await client.get("/panel/apps", headers=auth(client))
    assert response.status == 200
    body = await response.text()
    assert "暂无已安装应用" in body
    assert 'action="/panel/apps/install"' in body
    assert 'enctype="multipart/form-data"' in body
    assert "<script" not in body


async def test_list_page_lists_installed_app_with_active_revision(client):
    make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], str(client["tmp"] / "src" / "v1"))
    response = await client.get("/panel/apps", headers=auth(client))
    body = await response.text()
    assert APP_ID in body and "修订 r1" in body
    assert "editor_py@1.0.0" in body and "layout_ts@1.3.2" in body
    assert f'href="/panel/apps/{APP_ID}"' in body
    assert f'href="/panel/apps/{APP_ID}/upgrade"' in body


async def test_list_page_marks_last_upgrade_failure(client):
    make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], str(client["tmp"] / "src" / "v1"))
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"})
    plan = client["engine"].build_plan(v2, active=client["engine"].load_active(APP_ID))
    candidate = client["engine"].prepare_switch(plan)
    client["engine"].rollback(candidate.deployment_id, reason="候选健康检查失败")
    body = await (await client.get("/panel/apps", headers=auth(client))).text()
    assert "上次升级失败" in body


# --- 应用详情页（§6.5 三项 + 操作记录） ---


async def test_detail_page_shows_components_versions_and_empty_states(client):
    make_app(str(client["tmp"] / "src" / "v1"))
    result = install_version(client["engine"], str(client["tmp"] / "src" / "v1"))
    response = await client.get(f"/panel/apps/{APP_ID}", headers=auth(client))
    assert response.status == 200
    body = await response.text()
    assert "当前组件和版本" in body
    assert "editor_py@1.0.0" in body and "layout_ts@1.3.2" in body
    assert "修订 r1" in body
    assert "暂无升级失败记录" in body
    assert "暂无可恢复的旧修订" in body
    # 操作记录：op_id 编号 + activate 记录
    assert result.op_id in body
    assert "activate" in body and "完成" in body
    assert "<script" not in body


async def test_detail_page_shows_failure_reason_and_restorable_versions(client):
    engine = client["engine"]
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(engine, v1)  # r1 活跃
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"})
    install_version(engine, v2)  # r2 活跃，r1 变 rolled_back
    v3 = make_app(str(client["tmp"] / "src" / "v3"),
                  versions={"editor_py": "1.0.0", "layout_ts": "3.0.0"})
    plan = engine.build_plan(v3, active=engine.load_active(APP_ID))
    candidate = engine.prepare_switch(plan)
    engine.rollback(candidate.deployment_id, reason="候选握手失败：layout_ts 启动超时")
    # 另一条失败来源：ops_log 里 kind=activate status=failed 的 reason
    active = engine.load_active(APP_ID)
    op_id = engine.store.begin_op(active.deployment_id, "activate")
    engine.store.finish_op(op_id, "failed", reason="模拟激活失败：事务冲突重试耗尽")

    body = await (await client.get(f"/panel/apps/{APP_ID}", headers=auth(client))).text()
    assert "上次为什么升级失败" in body
    assert "候选握手失败：layout_ts 启动超时" in body
    assert "模拟激活失败：事务冲突重试耗尽" in body
    # 可恢复到哪个版本：r1 为 rolled_back 且可一键回退，r2 为当前活跃
    assert "可一键回退" in body and "修订 r1" in body
    assert "回退到此修订" in body
    assert engine.load_active(APP_ID).revision == 2


async def test_detail_page_unknown_app_is_404(client):
    response = await client.get("/panel/apps/no_such_app", headers=auth(client))
    assert response.status == 404


async def test_detail_page_ops_show_trace_link_when_present(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    result = install_version(client["engine"], v1)
    engine = client["engine"]
    engine.store.append_op_detail(result.op_id, "trace_id", "trace_abc123")
    body = await (await client.get(f"/panel/apps/{APP_ID}", headers=auth(client))).text()
    assert "trace_abc123" in body
    assert 'href="/panel?tab=logs"' in body


# --- 升级页：上传 → 差异预览 → 确认切换（两步、二次确认） ---


async def test_upgrade_full_flow_uses_real_build_plan(client):
    engine = client["engine"]
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(engine, v1)
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"})
    # 上传（wrapper 布局：包内一层顶层目录）
    response = await upload_package(client, zip_app(v2, wrapper=True))
    assert response.status == 302
    token = staging_token(response)

    # 预览页：差异表内容来自真实 build_plan
    response = await client.get(f"/panel/apps/{APP_ID}/upgrade?staging={token}", headers=auth(client))
    body = await response.text()
    assert "升级计划预览" in body
    assert "组件替换" in body and "layout_ts：1.3.2 → 2.0.0" in body
    assert "数据兼容性" in body
    assert "需作决定" in body  # 需作决定的差异置顶标色
    assert 'name="confirm"' in body and "确认切换" in body
    assert "受影响软件/账号/会话" in body  # §6.5 同一张差异表

    # 二次确认防误操作：未勾选复选框 → 拒绝执行
    response = await client.post(f"/panel/apps/{APP_ID}/upgrade/confirm",
                                 data={"staging": token}, headers=auth(client),
                                 allow_redirects=False)
    assert response.status == 200
    assert "请勾选" in await response.text()
    assert engine.load_active(APP_ID).revision == 1  # 未切换

    # 确认切换：prepare_switch → activate
    response = await client.post(f"/panel/apps/{APP_ID}/upgrade/confirm",
                                 data={"staging": token, "confirm": "1"}, headers=auth(client),
                                 allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].startswith(f"/panel/apps/{APP_ID}?msg=")
    active = engine.load_active(APP_ID)
    assert active.revision == 2 and active.component_versions["layout_ts"] == "2.0.0"
    body = await (await client.get(response.headers["Location"], headers=auth(client))).text()
    assert "已激活修订 r2（操作编号 op_" in body


async def test_upgrade_diff_shows_new_permission_and_data_version(client):
    engine = client["engine"]
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(engine, v1)
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"},
                  editor_perms=EDITOR_PERMS + ["read_member_profile"], data_version=2)
    # 上传（平铺布局：无顶层目录）
    response = await upload_package(client, zip_app(v2))
    assert response.status == 302
    token = staging_token(response)
    body = await (await client.get(f"/panel/apps/{APP_ID}/upgrade?staging={token}",
                                   headers=auth(client))).text()
    assert "新增权限" in body and "editor_py → read_member_profile" in body
    assert "data_version v1 → v2" in body
    # 受影响软件/账号/会话一列如实留空（[TODO]），无伪造的部署范围行
    assert "授权范围（软件 / 账号 / 会话）登记表属阶段五授权装配" in body
    # 同时预览上传入口仍在
    assert 'name="package"' in body


async def test_upgrade_diff_lists_binding_change(client):
    engine = client["engine"]
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(engine, v1)
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"},
                  bindings=[{"consumer": "editor_py", "alias": "layout",
                             "service": "flowerie.journal.layout", "major": 2,
                             "provider": "layout_ts"}])
    response = await upload_package(client, zip_app(v2))
    token = staging_token(response)
    body = await (await client.get(f"/panel/apps/{APP_ID}/upgrade?staging={token}",
                                   headers=auth(client))).text()
    assert "受影响绑定" in body
    assert "flowerie.journal.layout" in body


async def test_upgrade_page_without_staging_shows_upload_form_only(client):
    body = await (await client.get(f"/panel/apps/{APP_ID}/upgrade", headers=auth(client))).text()
    assert "升级计划预览" not in body
    assert 'action="/panel/apps/install"' in body


async def test_upgrade_rejects_package_of_other_app(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    other = make_app(str(client["tmp"] / "src" / "other"), app_id="other_app")
    response = await upload_package(client, zip_app(other), target_app=APP_ID)
    assert response.status == 200
    body = await response.text()
    assert "应用 ID 为 other_app" in body and "不一致" in body
    assert client["engine"].load_active(APP_ID).revision == 1
    assert client["engine"].load_active("other_app") is None


async def test_upgrade_confirm_with_expired_staging(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    response = await client.post(f"/panel/apps/{APP_ID}/upgrade/confirm",
                                 data={"staging": "deadbeef", "confirm": "1"},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 200
    assert "预览已过期" in await response.text()


async def test_conflicting_plan_shows_conflicts_without_confirm(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    bad = make_app(str(client["tmp"] / "src" / "bad"),
                   versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"},
                   missing=("layout_ts",))
    response = await upload_package(client, zip_app(bad))
    assert response.status == 302
    body = await (await client.get(response.headers["Location"], headers=auth(client))).text()
    assert "组件目录不存在" in body
    assert "存在冲突" in body
    assert 'name="confirm"' not in body  # 冲突计划不给提交入口
    assert client["engine"].load_active(APP_ID).revision == 1


async def test_upload_rejects_non_zip_and_missing_file(client):
    form = FormData()
    form.add_field("package", b"plain text", filename="notes.txt", content_type="text/plain")
    response = await client.post("/panel/apps/install", data=form, headers=auth(client),
                                 allow_redirects=False)
    assert response.status == 200
    assert "离线包必须是 .zip 文件" in await response.text()

    response = await client.post("/panel/apps/install", data={},
                                 headers=auth(client), allow_redirects=False)
    assert response.status == 200
    assert "未选择离线包文件" in await response.text()


async def test_upload_rejects_zip_slip(client):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("flowerie.app.json", "{}")
        archive.writestr("../evil.txt", "escaped")
    response = await upload_package(client, buffer.getvalue())
    assert response.status == 200
    assert "非法路径" in await response.text()
    # 恶意文件未落到暂存目录之外
    uploads = client["tmp"] / "apps" / "app_uploads"
    escaped = [p for p in uploads.rglob("evil.txt")] if uploads.is_dir() else []
    assert escaped == []


# --- 回退（真实引擎 API） ---


async def test_rollback_restores_previous_revision(client):
    engine = client["engine"]
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(engine, v1)
    v2 = make_app(str(client["tmp"] / "src" / "v2"),
                  versions={"editor_py": "1.0.0", "layout_ts": "2.0.0"})
    install_version(engine, v2)
    response = await client.post(f"/panel/apps/{APP_ID}/rollback",
                                 data={"reason": "测试回退"}, headers=auth(client),
                                 allow_redirects=False)
    assert response.status == 302
    assert engine.load_active(APP_ID).revision == 1
    assert engine.load_active(APP_ID).component_versions["layout_ts"] == "1.3.2"
    body = await (await client.get(response.headers["Location"], headers=auth(client))).text()
    assert "已回退到修订 r1（操作编号 op_" in body


async def test_rollback_without_active_revision_is_404(client):
    response = await client.post(f"/panel/apps/{APP_ID}/rollback",
                                 data={"reason": "x"}, headers=auth(client),
                                 allow_redirects=False)
    assert response.status == 404


# --- 卸载页（§6.4 主版本行为变化：两种确认路径都诚实） ---


async def test_uninstall_page_disables_both_buttons_with_todo(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    response = await client.get(f"/panel/apps/{APP_ID}/uninstall", headers=auth(client))
    body = await response.text()
    assert "保留可恢复数据" in body  # 默认卸载语义说明
    assert "删除数据" in body  # 显式第二选项
    assert body.count("disabled") >= 2  # 两个提交按钮均禁用
    assert "[TODO]" in body and "DeploymentEngine 尚无卸载 API" in body
    assert "<script" not in body


async def test_uninstall_post_refuses_without_fake_success(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    result = install_version(client["engine"], v1)
    headers = auth(client)
    # 默认卸载提交
    response = await client.post(f"/panel/apps/{APP_ID}/uninstall", data={},
                                 headers=headers, allow_redirects=False)
    assert response.status == 200
    body = await response.text()
    assert "尚未就绪" in body and "未执行任何操作" in body
    assert "「卸载」" in body
    # 删除数据（再次确认勾选）提交
    response = await client.post(f"/panel/apps/{APP_ID}/uninstall",
                                 data={"confirm": "1"}, headers=headers, allow_redirects=False)
    assert response.status == 200
    body = await response.text()
    assert "尚未就绪" in body and "「删除数据」" in body
    # 状态不变：部署仍然活跃（未假装提交）
    assert client["engine"].store.is_active(result.deployment.deployment_id)


async def test_uninstall_page_unknown_app_is_404(client):
    response = await client.get("/panel/apps/no_such_app/uninstall", headers=auth(client))
    assert response.status == 404


# --- 部署范围页（§4 表「部署到哪些软件和账号」） ---


async def test_scope_page_shows_bindings_and_permissions(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    response = await client.get(f"/panel/apps/{APP_ID}/scope", headers=auth(client))
    body = await response.text()
    assert "flowerie.journal.layout" in body
    assert "layout_ts" in body and "editor_py" in body and "v1" in body
    assert "group_command" in body  # 声明权限快照
    assert "[TODO]" in body  # 授权范围（软件/账号/会话）如实留空
    assert "<script" not in body


async def test_scope_page_empty_bindings_is_honest(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"), bindings=[])
    install_version(client["engine"], v1)
    response = await client.get(f"/panel/apps/{APP_ID}/scope", headers=auth(client))
    assert response.status == 200
    assert "暂无组件服务绑定" in await response.text()


async def test_scope_page_unknown_app_is_404(client):
    response = await client.get("/panel/apps/no_such_app/scope", headers=auth(client))
    assert response.status == 404


# --- 零 JS 基线 ---


async def test_all_app_pages_contain_no_script(client):
    v1 = make_app(str(client["tmp"] / "src" / "v1"))
    install_version(client["engine"], v1)
    headers = auth(client)
    urls = [
        "/panel/apps",
        f"/panel/apps/{APP_ID}",
        f"/panel/apps/{APP_ID}/upgrade",
        f"/panel/apps/{APP_ID}/uninstall",
        f"/panel/apps/{APP_ID}/scope",
    ]
    for url in urls:
        body = await (await client.get(url, headers=headers)).text()
        assert "<script" not in body, url


async def test_large_offline_package_reaches_preview(client):
    source = client["tmp"] / "large"
    make_app(source)
    (source / "layout_ts" / "assets.bin").write_bytes(bytes(1024**2))
    response = await upload_package(client, zip_app(source))
    assert response.status == 302
    assert staging_token(response)


@pytest.mark.parametrize("broken", [True, False])
async def test_rejected_package_cleans_staging(client, broken):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "missing app")
    payload = buffer.getvalue()
    response = await upload_package(client, payload[:-15] if broken else payload)
    assert response.status == 200
    assert "压缩包" in await response.text()
    assert not list((client["tmp"] / "apps" / "app_uploads").glob("*"))
