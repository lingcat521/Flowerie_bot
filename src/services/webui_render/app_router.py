"""应用管理 WebUI 的路由分发（3.0 阶段五 wave 8，纯新增模块）。

契约源：3.0.0.txt §6.5「应用管理和作者工具 · 管理页」与 §4 表「插件应用」一级入口。

本模块与 ``platform_router.py`` 同一风格（Web UI 应用服务器面：aiohttp ``web`` 做
HTTP 路由与响应，**不**做协议传输）：

- 路由：应用列表 / 应用详情 / 升级（上传 → 差异预览 → 确认切换两步）/ 回退 /
  卸载（§6.4 主版本行为变化）/ 部署范围。
- 鉴权：GET 与 POST 都沿用 ``web_ui.py`` 的会话鉴权（``_check_token``，导入复用）。
- 数据：全部来自 ``DeploymentEngine``（apps.db 真实读写），无数据如实显示「暂无」；
  后端未就绪的能力（卸载 / 清理）只渲染禁用按钮 + [TODO] 说明，**不准假提交**。
- 离线包上传：multipart POST，解包到 ``<data_dir>/app_uploads/<token>/`` 暂存目录
  （zip-slip / 符号链接 / 大小 / 数量全部受控），计划由 ``build_plan`` 真实生成；
  确认提交执行 ``prepare_switch → activate`` 两步事务。

零 JavaScript：所有写入都是标准服务端表单 POST，二次确认用 required 复选框。
"""
from __future__ import annotations

import functools
import os
import re
import secrets
import shutil
import time
import zipfile
from io import BytesIO
from typing import Any, Callable
from urllib.parse import quote

from aiohttp import web

from src.plugins.app_deploy import (
    AppDeployError,
    DeploymentEngine,
    InstallPlan,
)
from src.services.webui_render.app_pages import (
    UPLOAD_MAX_BYTES,
    app_url,
    build_app_detail,
    collect_apps,
    render_app_detail,
    render_app_scope,
    render_app_uninstall,
    render_apps_list,
    render_upgrade_page,
)
from src.services.webui_render.i18n_runtime import request_subject
from src.services.webui_render.platform_nav import build_platform_nav
from src.services.webui_render.platform_pages import render_platform_page
from src.services.webui_render.platform_services import (
    account_status_map,
    app_get,
    get_platform_services,
    pending_event_counts,
)
from src.services.webui_render.workspace_style import workspace_page_kind
from src.transport.webui_lifecycle import read_upload_form

_APP_ID_PATTERN = r"[A-Za-z0-9_.\-]{1,64}"
_MAX_EXTRACT_BYTES = 256 * 1024 * 1024  # 解包后总大小上限（256MB）
_MAX_EXTRACT_FILES = 1000
_MAX_EXTRACT_DEPTH = 8
_STAGING_TTL_SECONDS = 24 * 60 * 60  # 未确认暂存目录 TTL（24 小时）
_STAGING_MAX_ENTRIES = 16  # 暂存目录数量上限（超额按最旧清理）

# 引擎实例缓存：同一路径只开一次（apps.db 连接线程安全；测试经 app 容器注入）
_engine_cache: dict[str, DeploymentEngine] = {}


class UploadError(Exception):
    """离线包上传/解包错误（携带可展示原因）。"""


def _theme(request: Any) -> str:
    server = app_get(request, "webui_server")
    get_prefs = getattr(server, "_get_prefs", None)
    if not callable(get_prefs):
        return "default"
    try:
        return str(get_prefs().get("theme") or "default")
    except Exception:  # noqa: BLE001 - 主题读取失败回落默认，不阻断页面
        return "default"


def get_app_engine(request: Any) -> DeploymentEngine:
    """取数入口：优先读注入的引擎，否则按组合根规则懒开 apps.db 所在目录的引擎。

    main.py 组合根尚未装配 DeploymentEngine（阶段五集成事项）；未注入时按
    platform_services 的同一规则从 ``SETTINGS_DB_PATH`` 同目录推导数据目录，
    apps.db 落在该目录下（design.md §9 第 1 条三库同目录的延伸）。
    """
    injected = app_get(request, "app_deploy_engine")
    if isinstance(injected, DeploymentEngine):
        return injected
    server = app_get(request, "webui_server")
    settings_db = str(getattr(getattr(server, "config", None), "SETTINGS_DB_PATH", "./data/settings.db"))
    data_dir = os.path.dirname(os.path.abspath(settings_db)) or "."
    engine = _engine_cache.get(data_dir)
    if engine is None:
        engine = DeploymentEngine(data_dir)
        _engine_cache[data_dir] = engine
    return engine


def _require_auth(check_token: Callable[[web.Request], bool]) -> Callable:
    """会话鉴权装饰器：未登录一律 302 到 /panel（登录页），与 platform_router 同一方式。"""

    def decorator(handler: Callable) -> Callable:
        @functools.wraps(handler)
        async def wrapper(request: web.Request) -> web.StreamResponse:
            if not check_token(request):
                raise web.HTTPFound("/panel")
            return await handler(request)

        return wrapper

    return decorator


def _page(request: web.Request, body_html: str, *, page_title: str,
          page_description: str = "", msg_html: str = "") -> web.Response:
    """统一页面壳：软件导航（真实数据）+ panel.html 模板，与 platform_router 同一风格。"""
    services = get_platform_services(request)
    repo = services.account_repo
    nav = build_platform_nav(
        repo.list_platforms(), repo.list(),
        status_map=account_status_map(repo),
        pending_map=pending_event_counts(request),
        current_platform="apps",
    )
    server = app_get(request, "webui_server")
    return web.Response(
        text=render_platform_page(
            body_html=body_html, nav=nav, msg_html=msg_html,
            page_title=page_title, page_description=page_description,
            page_key=workspace_page_kind(request.path), theme=_theme(request),
            appearance=server._panel_appearance(subject=request_subject(server, request)),
        ),
        content_type="text/html", charset="utf-8",
    )


def _msg_html(text: str, ok: bool) -> str:
    from src.services.webui_render.pages import render_message
    return render_message(text, ok) if text else ""


# ================= 离线包暂存（解包受控，计划真实构建） =================


_STAGING_TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")


def _staging_root(engine: DeploymentEngine) -> str:
    return os.path.realpath(os.path.join(str(engine.data_dir), "app_uploads"))


def _staging_dir(engine: DeploymentEngine, token: str) -> str:
    token = str(token or "")
    if not _STAGING_TOKEN_RE.fullmatch(token):
        raise ValueError("非法暂存令牌")
    root = _staging_root(engine)
    target = os.path.realpath(os.path.join(root, token))
    try:
        inside = os.path.commonpath([root, target]) == root
    except ValueError:
        inside = False
    if not inside or target == root:
        raise ValueError("非法暂存路径")
    return target


def _remove_staging(engine: DeploymentEngine, token: str) -> None:
    """删除指定暂存目录（拒绝非法 token 与符号链接）。"""
    token = str(token or "")
    if not _STAGING_TOKEN_RE.fullmatch(token):
        return
    root = _staging_root(engine)
    candidate = os.path.join(root, token)
    if os.path.islink(candidate):
        return
    try:
        target = _staging_dir(engine, token)
    except ValueError:
        return
    shutil.rmtree(target, ignore_errors=True)


def _cleanup_stale_uploads(engine: DeploymentEngine, *, now: float | None = None,
                           max_age: float = _STAGING_TTL_SECONDS,
                           max_entries: int = _STAGING_MAX_ENTRIES) -> None:
    """TTL + 数量配额清理 app_uploads 暂存目录；不跟随/不删除符号链接。"""
    root = _staging_root(engine)
    if not os.path.isdir(root):
        return
    current = time.time() if now is None else now
    survivors: list[tuple[float, str]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            if not _STAGING_TOKEN_RE.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        if current - mtime > max_age:
            shutil.rmtree(entry.path, ignore_errors=True)
        else:
            survivors.append((mtime, entry.path))
    survivors.sort(key=lambda item: item[0])
    while len(survivors) > max_entries:
        _mtime, path = survivors.pop(0)
        shutil.rmtree(path, ignore_errors=True)


def _extract_zip(data: bytes, dest: str) -> None:
    """解包安全闸：zip-slip / 符号链接 / 文件数 / 总大小 / 目录深度全部拒绝。"""
    with zipfile.ZipFile(BytesIO(data)) as archive:
        infos = archive.infolist()
        if len(infos) > _MAX_EXTRACT_FILES:
            raise UploadError(f"包内文件数超过上限（{_MAX_EXTRACT_FILES} 个）")
        total = 0
        for info in infos:
            name = info.filename
            if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                raise UploadError(f"包内含非法路径: {name}")
            if len(name) > 1 and name[1] == ":":
                raise UploadError(f"包内含盘符路径: {name}")
            if info.is_dir():
                continue
            mode = info.external_attr >> 16
            if mode & 0o170000 == 0o120000:  # S_IFLNK
                raise UploadError(f"包内含符号链接，拒绝解包: {name}")
            if len(name.split("/")) > _MAX_EXTRACT_DEPTH:
                raise UploadError(f"包内目录深度超过上限（{_MAX_EXTRACT_DEPTH} 层）: {name}")
            total += info.file_size
            if total > _MAX_EXTRACT_BYTES:
                raise UploadError(f"解包后总大小超过上限（{_MAX_EXTRACT_BYTES} 字节）")
            archive.extract(info, dest)


def _app_root(dest: str) -> str | None:
    """应用根目录：单一顶层目录 → 该目录；否则以 flowerie.app.json 判定。"""
    entries = [name for name in os.listdir(dest) if not name.startswith(".")]
    if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
        return os.path.join(dest, entries[0])
    if os.path.isfile(os.path.join(dest, "flowerie.app.json")):
        return dest
    return None


def _save_upload(filename: str, data: bytes, engine: DeploymentEngine) -> tuple[str, str]:
    """Keep staging only for packages that can proceed to plan preview."""
    if not filename.lower().endswith(".zip"):
        raise UploadError("离线包必须是 .zip 文件")
    if len(data) > UPLOAD_MAX_BYTES:
        raise UploadError(f"上传文件超过大小上限（{UPLOAD_MAX_BYTES // (1024 * 1024)}MB）")
    token = secrets.token_hex(8)
    dest = _staging_dir(engine, token)
    os.makedirs(dest)
    try:
        _extract_zip(data, dest)
        app_root = _app_root(dest)
        if app_root is None:
            raise UploadError("压缩包内未找到应用目录（缺少 flowerie.app.json 或唯一顶层目录）")
        return token, app_root
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _plan_from_staging(engine: DeploymentEngine, app_root: str) -> InstallPlan:
    """从暂存目录真实构建计划：先探测 app_id，再以当前活跃修订为基准重算差异。

    每次预览/确认都重新构建（§6.4 第 1 条：审批期间活动版本已变就重新计算差异），
    页面不缓存计划对象，确认提交看到的差异一律以最新基准为准。
    """
    probe = engine.build_plan(app_root)
    active = engine.load_active(probe.app_id)
    return engine.build_plan(app_root, active=active)


def _manifest_conflicts(plan: InstallPlan) -> list[str]:
    """应用清单本身非法（format/id/data_version/components/bindings）→ 不可进入预览。"""
    return [str(c) for c in getattr(plan, "conflicts", [])
            if getattr(c, "kind", "") == "app_manifest"]


def _manifest_error_text(conflicts: list[str]) -> str:
    detail = "; ".join(conflicts[:3])
    return f"离线包清单不合法，无法生成升级计划：{detail}" if detail else "离线包清单不合法，无法生成升级计划"


def _staging_plan(engine: DeploymentEngine, app_id: str, staging: str) -> tuple[InstallPlan | None, list[str]]:
    """加载暂存计划并校验归属；返回 ``(plan, errors)``，plan 为 None 表示不可用。"""
    try:
        app_root = _staging_dir(engine, staging) if staging else ""
    except ValueError:
        return None, ["预览已过期或不存在，请重新上传离线包"]
    if not staging or not os.path.isdir(app_root):
        return None, ["预览已过期或不存在，请重新上传离线包"]
    try:
        plan = _plan_from_staging(engine, _app_root(app_root) or app_root)
    except Exception as exc:  # noqa: BLE001 - 不可信清单/字段异常统一收敛为可读错误
        _remove_staging(engine, staging)
        detail = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else ""
        return None, [f"离线包内容不合法，无法生成升级计划：{detail}" if detail
                      else "离线包内容不合法，无法生成升级计划"]
    manifest_conflicts = _manifest_conflicts(plan)
    if manifest_conflicts:
        _remove_staging(engine, staging)
        return None, [_manifest_error_text(manifest_conflicts)]
    if plan.app_id != app_id:
        return None, [f"暂存包的应用 ID 为 {plan.app_id}，与当前应用 {app_id} 不一致，已拒绝"]
    return plan, []


# ================= handler（各 ≤80 行，数据真实、失败如实） =================


async def handle_apps_list(request: web.Request) -> web.Response:
    """应用列表页：已安装应用（活跃修订优先）+ 上传安装离线包入口。"""
    engine = get_app_engine(request)
    _cleanup_stale_uploads(engine)
    body = render_apps_list(collect_apps(engine),
                            msg=request.query.get("msg", ""), ok=True)
    return _page(request, body, page_title="插件应用",
                  page_description="安装、版本、依赖、升级、回滚以及部署到哪些软件和账号。")


async def handle_app_upload(request: web.Request) -> web.Response:
    """上传离线包（multipart）：解包到暂存目录 → 生成计划 → 302 到升级页预览。"""
    engine = get_app_engine(request)
    _cleanup_stale_uploads(engine)
    try:
        form, filename, data = await read_upload_form(request, "package", UPLOAD_MAX_BYTES)
        target_app = str(form.get("app_id", "")).strip()
        if data is None:
            raise UploadError("未选择离线包文件（仅接受 .zip 上传）")
        token, app_root = _save_upload(filename, data, engine)
    except (UploadError, web.HTTPRequestEntityTooLarge, zipfile.BadZipFile, OSError,
            RuntimeError, NotImplementedError) as exc:
        if isinstance(exc, web.HTTPRequestEntityTooLarge):
            message = f"上传文件超过大小上限（{UPLOAD_MAX_BYTES // (1024 * 1024)}MB）"
        elif isinstance(exc, UploadError):
            message = str(exc)
        else:
            message = "无法读取压缩包，请检查文件完整性、压缩格式和可用存储空间"
        body = render_apps_list(collect_apps(engine))
        return _page(request, body, page_title="插件应用", msg_html=_msg_html(message, False))
    try:
        plan = _plan_from_staging(engine, app_root)
    except Exception as exc:  # noqa: BLE001 - 清单字段非法等异常 → 可读错误并清理本次暂存
        _remove_staging(engine, token)
        detail = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else ""
        message = (f"离线包内容不合法，无法生成升级计划：{detail}" if detail
                   else "离线包内容不合法，无法生成升级计划")
        body = render_apps_list(collect_apps(engine))
        return _page(request, body, page_title="插件应用",
                     msg_html=_msg_html(message, False))
    manifest_conflicts = _manifest_conflicts(plan)
    if manifest_conflicts:
        _remove_staging(engine, token)
        body = render_apps_list(collect_apps(engine))
        return _page(request, body, page_title="插件应用",
                     msg_html=_msg_html(_manifest_error_text(manifest_conflicts), False))
    if target_app and plan.app_id != target_app:
        _remove_staging(engine, token)
        view = build_app_detail(engine, target_app)
        errors = [f"上传包的应用 ID 为 {plan.app_id}，与当前应用 {target_app} 不一致，已拒绝安装"]
        body = render_upgrade_page(target_app, view, errors=errors)
        return _page(request, body, page_title=f"升级 — {target_app}",
                     msg_html=_msg_html("; ".join(errors), False))
    raise web.HTTPFound(f"{app_url(plan.app_id, 'upgrade')}?staging={token}")


async def handle_app_detail(request: web.Request) -> web.Response:
    """应用详情页（§6.5）：当前组件和版本 / 上次为什么升级失败 / 可恢复版本 / 操作记录。"""
    app_id = request.match_info["app_id"]
    view = build_app_detail(get_app_engine(request), app_id)
    if view is None:
        raise web.HTTPNotFound(text="应用不存在")
    body = render_app_detail(app_id, view, msg=request.query.get("msg", ""), ok=True)
    return _page(request, body, page_title=f"应用详情 — {app_id}",
                  page_description="当前组件和版本、上次升级失败原因、可恢复版本与操作记录。")


async def handle_app_upgrade(request: web.Request) -> web.Response:
    """升级页 GET：上传表单 + 可选的暂存计划差异预览（差异表来自真实 build_plan）。"""
    app_id = request.match_info["app_id"]
    engine = get_app_engine(request)
    _cleanup_stale_uploads(engine)
    view = build_app_detail(engine, app_id)
    staging = (request.query.get("staging") or "").strip()
    plan = None
    errors: list[str] = []
    if staging:
        plan, errors = _staging_plan(engine, app_id, staging)
    body = render_upgrade_page(app_id, view, plan=plan, staging=staging, errors=errors,
                               msg=request.query.get("msg", ""), ok=True)
    return _page(request, body, page_title=f"升级 — {app_id}",
                  page_description="上传新包，核对差异表后确认切换；需作决定的差异已置顶标色。")


async def handle_app_upgrade_confirm(request: web.Request) -> web.Response:
    """确认切换（两步中的第二步）：prepare_switch → activate，失败如实渲染。"""
    app_id = request.match_info["app_id"]
    engine = get_app_engine(request)
    _cleanup_stale_uploads(engine)
    view = build_app_detail(engine, app_id)
    form = await request.post()
    staging = str(form.get("staging", "")).strip()
    plan, errors = _staging_plan(engine, app_id, staging)
    if plan is not None and not plan.ok:
        errors = ["计划存在冲突，已拒绝执行（见下方冲突清单）"] + errors
    elif plan is not None and str(form.get("confirm", "")) != "1":
        errors = ["请勾选「我已核对上表差异」复选框后再提交"]
    if errors:
        body = render_upgrade_page(app_id, view, plan=plan, staging=staging, errors=errors)
        return _page(request, body, page_title=f"升级 — {app_id}",
                     msg_html=_msg_html("; ".join(errors), False))
    try:
        candidate = engine.prepare_switch(plan)
        result = engine.activate(plan, candidate)
    except AppDeployError as exc:
        body = render_upgrade_page(app_id, view, plan=plan, staging=staging,
                                   errors=[f"切换失败：{exc}"])
        return _page(request, body, page_title=f"升级 — {app_id}",
                     msg_html=_msg_html(f"切换失败：{exc}", False))
    finally:
        # prepare_switch 已复制到 candidates/，暂存目录无论成功失败都不再需要。
        _remove_staging(engine, staging)
    message = f"已激活修订 r{result.deployment.revision}（操作编号 {result.op_id}）"
    raise web.HTTPFound(f"{app_url(app_id)}?msg={quote(message)}")


async def handle_app_rollback(request: web.Request) -> web.Response:
    """回退到上一修订：DeploymentEngine.rollback 真实调用（§6.4 第 4 条）。"""
    app_id = request.match_info["app_id"]
    engine = get_app_engine(request)
    form = await request.post()
    reason = str(form.get("reason", "")).strip() or "WebUI 管理页回退"
    active = engine.load_active(app_id)
    view = build_app_detail(engine, app_id)
    if active is None or view is None:
        raise web.HTTPNotFound(text="应用不存在或无活跃修订，无法回退")
    try:
        result = engine.rollback(active.deployment_id, reason=reason)
    except AppDeployError as exc:
        body = render_app_detail(app_id, view, msg=f"回退失败：{exc}", ok=False)
        return _page(request, body, page_title=f"应用详情 — {app_id}",
                     msg_html=_msg_html(f"回退失败：{exc}", False))
    restored = result.restored.revision if result.restored else "?"
    message = f"已回退到修订 r{restored}（操作编号 {result.op_id}）"
    raise web.HTTPFound(f"{app_url(app_id)}?msg={quote(message)}")


async def handle_app_uninstall(request: web.Request) -> web.Response:
    """卸载页（§6.4 主版本行为变化）：GET 展示两项确认；POST 如实回复未就绪。

    DeploymentEngine 尚无卸载 API：POST 绝不假装成功，只转发「未就绪」说明，
    数据库状态保持不变（按钮在页面上也是禁用的）。
    """
    app_id = request.match_info["app_id"]
    engine = get_app_engine(request)
    view = build_app_detail(engine, app_id)
    if view is None:
        raise web.HTTPNotFound(text="应用不存在")
    message = ""
    if request.method == "POST":
        form = await request.post()
        deleting = str(form.get("confirm", "")) == "1"
        action = "「删除数据」" if deleting else "「卸载」"
        message = f"{action}尚未就绪：DeploymentEngine 无卸载/清理 API，未执行任何操作（见 [TODO] 说明）。"
    body = render_app_uninstall(app_id, view, msg=message, ok=False)
    return _page(request, body, page_title=f"卸载 — {app_id}",
                  page_description="默认卸载保留可恢复数据；删除数据为显式第二选项。")


async def handle_app_scope(request: web.Request) -> web.Response:
    """部署范围页（§4 表）：激活修订的绑定与授权范围只读视图。"""
    app_id = request.match_info["app_id"]
    view = build_app_detail(get_app_engine(request), app_id)
    if view is None:
        raise web.HTTPNotFound(text="应用不存在")
    body = render_app_scope(app_id, view)
    return _page(request, body, page_title=f"部署范围 — {app_id}",
                  page_description="该应用激活修订的组件服务绑定与授权范围（只读）。")


# ============================================================================
# 路由注册（在 web_ui.build_app() 中调用；唯一入口）


def _supersede_legacy_apps_skeleton(app: web.Application) -> None:
    """把 platform_router 注册的 ``/panel/apps`` 骨架页资源下线，让位给本模块实装页。

    platform_router.register 会注册 GET ``/panel/apps`` 的阶段四骨架页
    （render_skeleton）。本波次把该入口实装为应用管理列表页；platform_router
    属只读基线（硬门禁：不得修改），aiohttp 又不允许同路径重复注册，因此在
    注册前把该骨架资源从路由表下线。

    aiohttp 3.14 的 UrlDispatcher 同时维护 ``_resources`` 清单与 ``_resource_index``
    索引（resolve() 只查索引），因此两处都要清理——用 aiohttp 自己的
    ``unindex_resource`` 保持与上游一致，不做私房 hack，也不留 fallback 假装成功。
    """
    router = app.router
    resources = getattr(router, "_resources", None)
    if resources is None or not hasattr(router, "unindex_resource"):
        raise RuntimeError("aiohttp UrlDispatcher 缺少 _resources / unindex_resource，无法下线 /panel/apps 骨架页")
    for resource in list(resources):
        if getattr(resource, "canonical", "") == "/panel/apps":
            resources.remove(resource)
            router.unindex_resource(resource)


def register(app: web.Application, server: Any) -> None:
    """注册应用管理全部路由（GET/POST 均过会话鉴权）。"""
    check_token = getattr(server, "_check_token")

    def route(method: str, path: str, handler: Callable) -> None:
        app.router.add_route(method, path, _require_auth(check_token)(handler))

    _supersede_legacy_apps_skeleton(app)
    app_path = "/panel/apps/{app_id:%s}" % _APP_ID_PATTERN

    route("GET", "/panel/apps", handle_apps_list)
    route("POST", "/panel/apps/install", handle_app_upload)
    route("GET", app_path, handle_app_detail)
    route("GET", f"{app_path}/upgrade", handle_app_upgrade)
    route("POST", f"{app_path}/upgrade/confirm", handle_app_upgrade_confirm)
    route("POST", f"{app_path}/rollback", handle_app_rollback)
    route("GET", f"{app_path}/uninstall", handle_app_uninstall)
    route("POST", f"{app_path}/uninstall", handle_app_uninstall)
    route("GET", f"{app_path}/scope", handle_app_scope)


__all__ = ["register"]
