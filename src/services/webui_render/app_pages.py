"""应用管理 WebUI 页面的视图构建与渲染（3.0 阶段五 wave 8，纯新增模块，零 JS）。

契约源：``/storage/emulated/0/3.0.0.txt`` §6.5「应用管理和作者工具 · 管理页」与
§4 表格「插件应用」一级入口（安装、版本、依赖、升级、回滚以及部署到哪些软件和账号），
以及 docs/3.0/design.md §0 总则（绝不 FAKE PASS / 服务端表单 / 新模块 ≤700 行）。

本模块与 ``platform_pages.py`` 同一风格：**渲染层不造假**——所有数据来自
``DeploymentEngine``（apps.db 真实读取），任何字段无数据时如实渲染「暂无」；
后端尚未就绪的能力（卸载、授权范围登记）一律禁用按钮 + [TODO] 说明，
绝不假装提交成功（§6.4「主版本的公开行为变化」：默认卸载 = 移除运行部署 +
撤销授权 + 保留可恢复数据；删除数据为显式第二选项）。

页面复用 panel.css 既有类（.group / .row / .btn / .badge / .mcp-card / table），
不引入新 CSS 文件，不引入 JavaScript。本模块**不 import aiohttp**（Gate P：
services 层 aiohttp 使用基线锁定在 webui_render/platform_router.py 等服务器面模块）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from html import escape
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

from src.plugins.app_deploy import DeploymentEngine, InstallPlan
from src.plugins.app_deploy_state import Deployment

__all__ = [
    "UPLOAD_MAX_BYTES",
    "app_url",
    "build_app_detail",
    "build_diff_rows",
    "collect_apps",
    "render_app_detail",
    "render_app_scope",
    "render_app_uninstall",
    "render_apps_list",
    "render_upgrade_page",
]

# 未就绪能力的诚实登记（页面上禁用按钮 + 说明，不准假提交）
UNINSTALL_TODO = (
    "[TODO] DeploymentEngine 尚无卸载 API（生命周期缺卸载/清理入口）。"
    "§6.4 计划语义：默认「卸载」= 移除运行部署 + 撤销授权 + 保留可恢复数据；"
    "「删除数据」为显式第二选项。引擎提供该 API 前按钮保持禁用，不假装提交。"
)
SCOPE_TODO = (
    "[TODO] 应用部署的授权范围（软件 / 账号 / 会话）登记表属阶段五授权装配，"
    "apps.db 尚无 session_scope 表；此列保持为空，不以示例填充。"
)

UPLOAD_MAX_BYTES = 64 * 1024 * 1024  # 离线包上传大小上限（64MB，防内存膨胀）


def _esc(value) -> str:
    return escape("" if value is None else str(value))


def app_url(app_id: str, page: str = "") -> str:
    """应用管理子页 URL：``/panel/apps/{app_id}[/{page}]``。"""
    base = f"/panel/apps/{quote(app_id, safe='')}"
    return f"{base}/{quote(page, safe='/')}" if page else base


def _fmt_at(at: Any) -> str:
    if not at:
        return "—"
    try:
        return datetime.fromtimestamp(float(at)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return str(at)


def _empty_hint(text: str = "暂无") -> str:
    return f'<div class="hint">{_esc(text)}</div>'


# ================= 视图构建（只读访问 DeploymentEngine / apps.db） =================


def _app_ids(engine: DeploymentEngine) -> list[str]:
    """以只读连接枚举 apps.db 中出现过的全部 app_id（表缺失如实返回空）。"""
    try:
        conn = sqlite3.connect(f"file:{engine.db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute("SELECT DISTINCT app_id FROM deployments ORDER BY app_id").fetchall()
        return [str(r[0]) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def collect_apps(engine: DeploymentEngine) -> list[dict]:
    """已安装应用：按 app_id 聚合 deployments，有活跃修订的应用优先（§4 表「插件应用」）。

    每条返回 ``{app_id, active, revisions, latest_failure_reason, restorable_count,
    deployment_count}``，全部字段来自 apps.db 真实记录。
    """
    apps: list[dict] = []
    for app_id in _app_ids(engine):
        deps = engine.store.list_deployments(app_id)  # 按 revision 升序
        if not deps:
            continue
        active = next((d for d in reversed(deps) if d.status == "active"), None)
        failed = [d for d in deps if d.status == "failed" and d.failure_reason]
        restorable = [d for d in deps if d.status == "rolled_back"]
        apps.append({
            "app_id": app_id,
            "active": active,
            "revisions": [d.revision for d in deps],
            "latest_failure_reason": failed[-1].failure_reason if failed else "",
            "restorable_count": len(restorable),
            "deployment_count": len(deps),
        })
    apps.sort(key=lambda a: (a["active"] is None, a["app_id"]))
    return apps


def build_app_detail(engine: DeploymentEngine, app_id: str) -> Optional[dict]:
    """应用详情视图：当前组件和版本 / 上次为什么升级失败 / 可恢复到哪个版本 / 操作记录。

    失败原因的两条来源（§6.5）：``Deployment.failure_reason``（候选失败落库）与
    ``ops_log`` 里 kind=activate status=failed 的 ``reason``；后者按 ``at`` 取最新。
    """
    deps = engine.store.list_deployments(app_id)
    if not deps:
        return None
    active = engine.load_active(app_id)
    failures: list[dict] = []
    for dep in deps:
        if dep.status == "failed" and dep.failure_reason:
            failures.append({"where": f"候选修订 r{dep.revision}", "reason": dep.failure_reason, "at": None})
    revision_of = {d.deployment_id: d.revision for d in deps}
    ops: list[dict] = []
    for dep in deps:
        for op in engine.store.list_ops(dep.deployment_id):
            ops.append({**op, "revision": revision_of.get(dep.deployment_id)})
    ops.sort(key=lambda o: float(o.get("at") or 0))
    for op in ops:
        if op.get("kind") == "activate" and op.get("status") == "failed" and op.get("reason"):
            failures.append({"where": f"激活操作 {op['op_id']}", "reason": op["reason"], "at": op.get("at")})
    # 有时间戳的 ops 记录优先（其发生时刻最明确）；同组内按时间倒序
    failures.sort(key=lambda f: (f["at"] is None, -float(f["at"] or 0)))
    restorables = [d for d in reversed(deps)
                   if d.status == "rolled_back" and (active is None or d.revision < active.revision)]
    permissions = engine.store.list_permissions(active.deployment_id) if active else {}
    bindings = engine.store.list_bindings(active.deployment_id) if active else []
    return {
        "app_id": app_id,
        "active": active,
        "deps": deps,
        "failures": failures,
        "restorables": restorables,
        "ops": ops,
        "permissions": permissions,
        "bindings": bindings,
    }


def build_diff_rows(plan: InstallPlan, active: Optional[Deployment],
                    active_permissions: Mapping[str, list],
                    active_bindings: Sequence[Mapping[str, Any]]) -> list[dict]:
    """升级差异表的行集合（§6.5：组件替换、新增权限、受影响绑定、数据兼容性……）。

    「需作决定」的行（decision=True）在渲染时置顶标色——手机端优先展示需要
    管理员作决定的差异（§6.5）。受影响的软件 / 账号 / 会话一列因授权范围登记
    尚未接入而如实留空（见 SCOPE_TODO），不以示例填充。
    """
    rows: list[dict] = []
    if active is None:
        rows.append({"category": "数据兼容性", "text": "首次安装：暂无历史数据，不涉及数据迁移", "decision": False})
    else:
        old_dv, new_dv = int(active.data_version), int(plan.data_version)
        if new_dv == old_dv:
            rows.append({"category": "数据兼容性",
                         "text": f"data_version v{new_dv} 与当前一致，旧修订可直接读取新数据", "decision": False})
        elif new_dv > old_dv:
            rows.append({"category": "数据兼容性",
                         "text": f"data_version v{old_dv} → v{new_dv}：升级后旧代码无法读取新格式数据，"
                                 "回退需显式确认数据降级", "decision": True})
        else:
            rows.append({"category": "数据兼容性",
                         "text": f"data_version v{old_dv} → v{new_dv}：数据格式降级，需确认旧代码兼容当前数据",
                         "decision": True})
    diff = plan.permissions
    for change in sorted(diff.added, key=lambda c: c.component):
        perms = ", ".join(change.permissions) or "无声明权限"
        rows.append({"category": "新增组件",
                     "text": f"{change.component} {change.new_version}（{perms}）", "decision": True})
    for change in sorted(diff.changed, key=lambda c: c.component):
        rows.append({"category": "组件替换",
                     "text": f"{change.component}：{change.old_version} → {change.new_version}", "decision": True})
    for change in sorted(diff.removed, key=lambda c: c.component):
        rows.append({"category": "移除组件",
                     "text": f"{change.component} {change.old_version}", "decision": True})
    if active is not None:
        for comp in sorted(plan.permissions_snapshot):
            old = set(active_permissions.get(comp, []))
            new = set(plan.permissions_snapshot.get(comp, []))
            if comp not in active.component_versions:
                continue  # 新增组件的权限已在其行内展示
            for perm in sorted(new - old):
                rows.append({"category": "新增权限", "text": f"{comp} → {perm}", "decision": True})
            for perm in sorted(old - new):
                rows.append({"category": "移除权限", "text": f"{comp} → {perm}", "decision": False})
        old_bindings = {str(b.get("alias", "")): b for b in active_bindings}
        new_aliases = {str(b.get("alias", "")) for b in plan.bindings}
        for binding in sorted(plan.bindings, key=lambda b: str(b.get("alias", ""))):
            alias = str(binding.get("alias", ""))
            old = old_bindings.get(alias)
            new_desc = f"{binding.get('provider', '')}（{binding.get('service', '')}@{binding.get('major', 1)}）"
            if old is None:
                rows.append({"category": "受影响绑定", "text": f"新增服务绑定 {alias} → {new_desc}", "decision": False})
            elif (str(old.get("provider_component", "")), int(old.get("major", 1))) != (
                    str(binding.get("provider", "")), int(binding.get("major", 1))):
                rows.append({"category": "受影响绑定",
                             "text": f"绑定 {alias} 提供方 {old.get('provider_component', '')} → {new_desc}",
                             "decision": False})
        for alias in sorted(old_bindings.keys() - new_aliases):
            rows.append({"category": "受影响绑定", "text": f"移除服务绑定 {alias}", "decision": False})
    rows.append({"category": "受影响软件/账号/会话", "text": SCOPE_TODO, "decision": False})
    rows.sort(key=lambda r: (not r["decision"], r["category"], r["text"]))
    return rows


# ================= 渲染（纯函数，数据进 → HTML 出） =================


def _msg_html(msg: str, ok: bool = True) -> str:
    from src.services.webui_render.pages import render_message
    return render_message(msg, ok) if msg else ""


def _status_badge(status: str) -> str:
    css = {"active": "ok", "failed": "err", "rolled_back": "warn", "candidate": "warn"}.get(status)
    label = {"active": "活跃", "failed": "失败", "rolled_back": "已回退", "candidate": "候选"}.get(status, status)
    if css:
        return f'<span class="badge {css}">{_esc(label)}</span>'
    return f'<span class="badge">{_esc(label)}</span>'


def render_apps_list(apps: Sequence[Mapping[str, Any]], *, msg: str = "", ok: bool = True) -> str:
    """应用列表页（/panel/apps）：已安装应用 + 「上传安装离线包」入口。"""
    parts = ['<fieldset class="group"><legend>插件应用</legend>']
    parts.append('<div class="hint">安装、版本、依赖、升级、回滚以及部署到哪些软件和账号。'
                 "软件内部的「应用」页只管理当前账号的授权。</div>")
    parts.append(_msg_html(msg, ok))
    if not apps:
        parts.append(_empty_hint("暂无已安装应用。上传离线包开始安装第一个应用。"))
    for app in apps:
        active: Optional[Deployment] = app["active"]
        if active is not None:
            head = (f'<a href="{_esc(app_url(app["app_id"]))}"><b>{_esc(app["app_id"])}</b></a>'
                    f'{_status_badge("active")}'
                    f'<span class="badge">修订 r{_esc(active.revision)}</span>'
                    f'<span class="badge">数据 v{_esc(active.data_version)}</span>')
            meta = " · ".join(f"{_esc(comp)}@{_esc(ver)}" for comp, ver in sorted(active.component_versions.items()))
            meta = f"当前组件：{meta or '—'}"
        else:
            head = (f'<a href="{_esc(app_url(app["app_id"]))}"><b>{_esc(app["app_id"])}</b></a>'
                    f'<span class="badge warn">无活跃修订</span>')
            meta = f"{app['deployment_count']} 条部署记录，均未激活"
        extra = ""
        if app["latest_failure_reason"]:
            extra = '<span class="badge err">上次升级失败</span>'
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head">{head}{extra}'
            f'<a class="btn small" href="{_esc(app_url(app["app_id"]))}">详情</a>'
            f'<a class="btn small" href="{_esc(app_url(app["app_id"], "upgrade"))}">升级</a></div>'
            f'<div class="mcp-card-meta">{_esc(meta)}</div>'
            f'<div class="mcp-card-meta">部署记录 {app["deployment_count"]} 条 · 可回退版本 {app["restorable_count"]} 个'
            f' · 历史修订 r{min(app["revisions"])}–r{max(app["revisions"])}</div></div>'
        )
    parts.append(
        '<form method="post" action="/panel/apps/install" enctype="multipart/form-data">'
        '<div class="row"><label class="row-info" for="app-package"><span class="row-title">'
        '上传安装离线包</span><span class="row-key">package（.zip）</span></label>'
        '<div class="row-control"><input type="file" name="package" id="app-package" accept=".zip" required>'
        f'<span class="hint">离线包为 ZIP，内含 flowerie.app.json 与组件目录（§6.5 flowerie app pack 产物）；'
        f"上限 {UPLOAD_MAX_BYTES // (1024 * 1024)}MB。上传后先展示安装计划与差异表，再确认切换。</span>"
        "</div></div>"
        '<div class="row"><div class="row-control"><button type="submit" class="btn">上传并生成安装计划</button></div></div>'
        "</form></fieldset>"
    )
    return "".join(parts)


def _render_ops_table(ops: Sequence[Mapping[str, Any]]) -> str:
    """操作记录：每行一个 op_id 编号，detail 内有 trace_id 则展示跨插件 trace 链接（§6.5）。"""
    parts = ['<div class="table-wrap"><table><thead><tr><th>编号 op_id</th><th>类型</th><th>修订</th>'
             "<th>尝试</th><th>状态</th><th>原因 / 明细</th><th>时间</th></tr></thead><tbody>"]
    for op in ops:
        detail = op.get("detail") or {}
        trace_id = detail.get("trace_id")
        if isinstance(trace_id, (list, tuple)) and trace_id:
            trace_id = trace_id[0]
        trace_html = (f' · 跨插件 trace：<a href="/panel?tab=logs"><code>{_esc(trace_id)}</code></a>'
                      if trace_id else "")
        outbound = detail.get("outbound_messages") or []
        outbound_html = f" · 已发消息 {len(outbound)} 条（恢复时不自动重发）" if outbound else ""
        reason = op.get("reason") or ""
        status = {"done": "完成", "failed": "失败", "pending": "进行中"}.get(op.get("status"), op.get("status"))
        parts.append(
            f"<tr><td><code>{_esc(op.get('op_id'))}</code></td><td>{_esc(op.get('kind'))}</td>"
            f"<td>r{_esc(op.get('revision'))}</td><td>{_esc(op.get('attempts'))}</td>"
            f"<td>{_esc(status)}</td>"
            f"<td>{_esc(reason)}{trace_html}{outbound_html}</td>"
            f"<td>{_esc(_fmt_at(op.get('at')))}</td></tr>"
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _render_components(permissions: Mapping[str, list]) -> str:
    if not permissions:
        return _empty_hint("暂无权限快照记录")
    parts = []
    for comp in sorted(permissions):
        perms = ", ".join(permissions[comp]) or "无声明权限"
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head"><b>{_esc(comp)}</b>'
            f'<span class="badge">声明权限 {len(permissions[comp])} 项</span></div>'
            f'<div class="mcp-card-meta">{_esc(perms)}</div></div>'
        )
    return "".join(parts)


def render_app_detail(app_id: str, view: Mapping[str, Any], *,
                      msg: str = "", ok: bool = True) -> str:
    """应用详情页（§6.5）：当前组件和版本 / 上次为什么升级失败 / 可恢复到哪个版本 / 操作记录。"""
    active: Optional[Deployment] = view["active"]
    base = app_url(app_id)
    parts = [f'<fieldset class="group"><legend>应用详情 — {_esc(app_id)}</legend>']
    parts.append(_msg_html(msg, ok))
    if active is not None:
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head"><b>当前组件和版本</b>'
            f'{_status_badge("active")}<span class="badge">修订 r{_esc(active.revision)}</span>'
            f'<span class="badge">数据版本 v{_esc(active.data_version)}</span></div>'
            f'<div class="mcp-card-meta">部署 {_esc(active.deployment_id)} · 激活于 {_esc(_fmt_at(active.activated_at))}</div></div>'
        )
        comps = " · ".join(f"{_esc(c)}@{_esc(v)}" for c, v in sorted(active.component_versions.items()))
        parts.append(f'<div class="mcp-card-meta">{comps or "暂无组件"}</div>')
    else:
        parts.append('<div class="mcp-card"><div class="mcp-card-head"><b>当前组件和版本</b>'
                     '<span class="badge warn">无活跃修订</span></div>'
                     '<div class="mcp-card-meta">该应用有部署记录但无已激活修订（全部候选/失败/已回退）。</div></div>')
    parts.append(
        '<div class="actions-row">'
        f'<a class="btn" href="{_esc(base)}/upgrade">升级</a>'
        f'<a class="btn small" href="{_esc(base)}/scope">部署范围</a>'
        f'<a class="btn small danger" href="{_esc(base)}/uninstall">卸载</a>'
        "</div>"
    )
    parts.append("</fieldset>")

    parts.append('<fieldset class="group"><legend>上次为什么升级失败</legend>')
    failures = view["failures"]
    if failures:
        for failure in failures:
            parts.append(
                f'<div class="mcp-card"><div class="mcp-card-head"><b>{_esc(failure["where"])}</b>'
                f'<span class="badge err">失败</span></div>'
                f'<div class="mcp-card-meta">{_esc(failure["reason"])}</div>'
                f'<div class="mcp-card-meta">发生时间 {_esc(_fmt_at(failure["at"]))}</div></div>'
            )
    else:
        parts.append(_empty_hint("暂无升级失败记录"))
    parts.append("</fieldset>")

    parts.append('<fieldset class="group"><legend>可恢复到哪个版本</legend>')
    restorables: list[Deployment] = view["restorables"]
    if active is None:
        parts.append(_empty_hint("当前无活跃修订，无可回退目标"))
    elif not restorables:
        parts.append(_empty_hint("暂无可恢复的旧修订（rolled_back / 旧 active 记录为空）"))
    else:
        parts.append(
            '<div class="hint">按数据情况回退（§6.4 第 4 条）：引擎仅支持回退到上一修订；'
            "更早的快照需经显式快照恢复流程。</div>"
        )
        for index, dep in enumerate(restorables):
            comps = " · ".join(f"{_esc(c)}@{_esc(v)}" for c, v in sorted(dep.component_versions.items()))
            if index == 0:
                parts.append(
                    f'<div class="mcp-card"><div class="mcp-card-head"><b>修订 r{_esc(dep.revision)}</b>'
                    f'{_status_badge("rolled_back")}<span class="badge warn">可一键回退</span></div>'
                    f'<div class="mcp-card-meta">{_esc(comps)}</div>'
                    f'<form method="post" action="{_esc(base)}/rollback" class="inline-form">'
                    f'<input type="hidden" name="reason" value="WebUI 管理页回退到 r{dep.revision}">'
                    '<button type="submit" class="btn small">回退到此修订</button></form></div>'
                )
            else:
                parts.append(
                    f'<div class="mcp-card"><div class="mcp-card-head"><b>修订 r{_esc(dep.revision)}</b>'
                    f'{_status_badge("rolled_back")}</div>'
                    f'<div class="mcp-card-meta">{_esc(comps)}</div>'
                    '<div class="hint">更早快照：引擎尚不支持任意点恢复 [TODO]，需显式快照恢复流程。</div></div>'
                )
    parts.append("</fieldset>")

    parts.append('<fieldset class="group"><legend>操作记录（op_id 编号 · 可关联跨插件 trace）</legend>')
    ops: list[dict] = view["ops"]
    if ops:
        parts.append(_render_ops_table(ops))
    else:
        parts.append(_empty_hint("暂无操作记录"))
    parts.append("</fieldset>")
    return "".join(parts)


def _render_steps(plan: InstallPlan) -> str:
    if not plan.steps:
        return ""
    parts = ["<ul>"]
    for step in plan.steps:
        parts.append(f"<li><code>{_esc(step.kind)}</code> {_esc(step.target)} — {_esc(step.detail)}"
                     f"（{_esc(step.status)}）</li>")
    parts.append("</ul>")
    return "".join(parts)


def _render_conflicts(plan: InstallPlan) -> str:
    if not plan.conflicts:
        return ""
    parts = ['<div class="msg err">']
    for conflict in plan.conflicts:
        parts.append(f"<div>{_esc(str(conflict))}</div>")
    parts.append("</div>")
    return "".join(parts)


def _render_diff_table(rows: Sequence[Mapping[str, Any]]) -> str:
    """差异表（§6.5 同一张差异表）：需作决定的行置顶并标色（手机端优先）。"""
    parts = ['<div class="table-wrap"><table><thead><tr><th>差异类别</th><th>内容</th></tr></thead><tbody>']
    for row in rows:
        badge = '<span class="badge err">需作决定</span>' if row["decision"] else ""
        parts.append(
            f'<tr><td>{badge}{_esc(row["category"])}</td><td>{_esc(row["text"])}</td></tr>'
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def render_upgrade_page(app_id: str, view: Optional[Mapping[str, Any]], *,
                        plan: Optional[InstallPlan] = None, staging: str = "",
                        errors: Sequence[str] = (), msg: str = "", ok: bool = True) -> str:
    """升级页：上传新包 → 展示 build_plan 差异表 → 确认切换（两步、二次确认）。

    GET 无 ``staging`` 时只渲染上传表单；有 ``staging`` 时从暂存目录重新构建计划，
    差异表内容即真实 ``build_plan`` 输出（审批期间活动版本已变时自动按最新基准重算，
    §6.4 第 1 条）。
    """
    active: Optional[Deployment] = view["active"] if view else None
    base = app_url(app_id)
    parts = [f'<fieldset class="group"><legend>升级 — {_esc(app_id)}</legend>']
    parts.append(_msg_html(msg, ok))
    if errors:
        parts.append("<div class='msg err'>" + "".join(f"<div>{_esc(e)}</div>" for e in errors) + "</div>")
    if active is not None:
        comps = " · ".join(f"{_esc(c)}@{_esc(v)}" for c, v in sorted(active.component_versions.items()))
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head"><b>当前活跃修订</b>'
            f'<span class="badge">r{_esc(active.revision)}</span>'
            f'<span class="badge">数据 v{_esc(active.data_version)}</span></div>'
            f'<div class="mcp-card-meta">{_esc(comps)}</div></div>'
        )
    else:
        parts.append('<div class="hint">该应用尚无活跃修订：上传的包将作为首次安装激活。</div>')
    parts.append(
        f'<form method="post" action="/panel/apps/install" enctype="multipart/form-data">'
        f'<input type="hidden" name="app_id" value="{_esc(app_id)}">'
        '<div class="row"><label class="row-info" for="upgrade-package"><span class="row-title">'
        '上传新版本离线包</span><span class="row-key">package（.zip）</span></label>'
        '<div class="row-control"><input type="file" name="package" id="upgrade-package" accept=".zip" required>'
        f'<span class="hint">上限 {UPLOAD_MAX_BYTES // (1024 * 1024)}MB；上传后展示差异表，确认后才切换。</span>'
        "</div></div>"
        '<div class="row"><div class="row-control"><button type="submit" class="btn">上传并生成升级计划</button></div></div>'
        "</form>"
    )
    parts.append("</fieldset>")
    if plan is None:
        return "".join(parts)

    parts.append(f'<fieldset class="group"><legend>升级计划预览 — {_esc(plan.app_id)}</legend>')
    parts.append(_render_conflicts(plan))
    if plan.ok:
        rows = build_diff_rows(
            plan, active,
            view["permissions"] if view else {},
            view["bindings"] if view else [],
        )
        decision_count = sum(1 for r in rows if r["decision"])
        parts.append(
            f'<div class="hint">计划 {len(plan.steps)} 个步骤 · 差异 {len(rows)} 行'
            f"（其中 {decision_count} 项需管理员作决定，已置顶标色）。"
            f'部署标识 <code>{_esc(plan.deployment_id)}</code>。</div>'
        )
        parts.append(_render_diff_table(rows))
        parts.append("<details><summary>计划步骤明细</summary>" + _render_steps(plan) + "</details>")
        parts.append(
            f'<form method="post" action="{_esc(base)}/upgrade/confirm">'
            f'<input type="hidden" name="staging" value="{_esc(staging)}">'
            '<div class="row"><label class="row-info" for="upgrade-confirm">'
            '<span class="row-title">确认切换</span><span class="row-key">二次确认，防误操作</span></label>'
            '<div class="row-control"><label><input type="checkbox" name="confirm" value="1" required> '
            "我已核对上表差异，确认执行准备切换并激活新修订</label></div></div>"
            '<div class="row"><div class="row-control"><button type="submit" class="btn">确认切换</button></div></div>'
            "</form>"
        )
    else:
        parts.append(
            '<div class="hint">计划存在冲突，拒绝进入准备切换（§6.4 第 1 条）。'
            "修正包后重新上传；不会执行任何提交。</div>"
        )
        parts.append(_render_steps(plan))
    parts.append("</fieldset>")
    return "".join(parts)


def render_app_scope(app_id: str, view: Optional[Mapping[str, Any]]) -> str:
    """部署范围页（§4 表「部署到哪些软件和账号」）：激活修订的绑定与授权范围只读视图。"""
    active: Optional[Deployment] = view["active"] if view else None
    parts = [f'<fieldset class="group"><legend>部署范围 — {_esc(app_id)}</legend>']
    if active is None:
        parts.append(_empty_hint("该应用无活跃修订，暂无部署范围可展示"))
        parts.append("</fieldset>")
        return "".join(parts)
    parts.append(
        f'<div class="hint">展示该应用激活修订 r{_esc(active.revision)} 的组件服务绑定与声明权限。'
        "授权范围（软件 / 账号 / 会话）属阶段五授权装配，未接入前如实显示暂无。</div>"
    )
    bindings: list[dict] = view["bindings"] if view else []
    parts.append("<div class='table-wrap'><table><thead><tr><th>调用别名</th><th>服务</th>"
                 "<th>提供方组件</th><th>消费方组件</th><th>主版本</th></tr></thead><tbody>")
    if bindings:
        for binding in bindings:
            parts.append(
                f"<tr><td><code>{_esc(binding.get('alias'))}</code></td>"
                f"<td>{_esc(binding.get('service'))}</td>"
                f"<td>{_esc(binding.get('provider_component'))}</td>"
                f"<td>{_esc(binding.get('consumer_component'))}</td>"
                f"<td>v{_esc(binding.get('major'))}</td></tr>"
            )
    else:
        parts.append('<tr><td colspan="5">暂无组件服务绑定（bindings 表为空）</td></tr>')
    parts.append("</tbody></table></div>")
    parts.append('<div class="mcp-card"><div class="mcp-card-head"><b>声明权限快照</b></div>')
    permissions: dict = view["permissions"] if view else {}
    if permissions:
        for comp in sorted(permissions):
            parts.append(
                f'<div class="mcp-card-meta">{_esc(comp)}：{_esc(", ".join(permissions[comp]) or "无声明权限")}</div>'
            )
    else:
        parts.append('<div class="mcp-card-meta">暂无声明权限（app_permissions 表为空）</div>')
    parts.append("</div>")
    parts.append(
        '<div class="mcp-card"><div class="mcp-card-head"><b>授权范围（软件 / 账号 / 会话）</b></div>'
        f'<div class="hint">{_esc(SCOPE_TODO)}</div></div>'
    )
    parts.append("</fieldset>")
    return "".join(parts)


def render_app_uninstall(app_id: str, view: Optional[Mapping[str, Any]], *,
                         msg: str = "", ok: bool = False) -> str:
    """卸载页（§6.4 主版本行为变化）：默认卸载保留可恢复数据；删除数据为显式第二选项。

    DeploymentEngine 尚无卸载 API：两个提交按钮均禁用并附 [TODO] 说明，
    POST 处理器也只是如实回复「未就绪」，绝不假装提交成功。
    """
    active: Optional[Deployment] = view["active"] if view else None
    base = app_url(app_id)
    parts = [f'<fieldset class="group"><legend>卸载 — {_esc(app_id)}</legend>']
    parts.append(_msg_html(msg, ok))
    if active is None:
        parts.append(_empty_hint("该应用无活跃修订，没有可移除的运行部署"))
    else:
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head"><b>当前运行部署</b>'
            f'<span class="badge">修订 r{_esc(active.revision)}</span></div>'
            f'<div class="mcp-card-meta">{_esc(active.deployment_id)}</div></div>'
        )
    parts.append(
        '<div class="mcp-card"><div class="mcp-card-head"><b>默认「卸载」（保留可恢复数据）</b></div>'
        '<div class="mcp-card-meta">3.0 的语义（§6.4 主版本行为变化）：移除运行部署、撤销授权，'
        "并保留可恢复数据。旧式目录在卸载时完整归档，托管数据按应用归属保存。</div>"
        f'<div class="hint">{_esc(UNINSTALL_TODO)}</div>'
        f'<form method="post" action="{_esc(base)}/uninstall">'
        '<button type="submit" class="btn" disabled>卸载（移除部署 + 撤销授权 + 保留数据）</button>'
        "</form></div>"
    )
    parts.append(
        '<div class="mcp-card"><div class="mcp-card-head"><b>「删除数据」（显式第二选项）</b></div>'
        '<div class="mcp-card-meta">彻底清理：需要再次确认。依赖旧卸载行为做清理的管理脚本需要更新。</div>'
        f'<div class="hint">{_esc(UNINSTALL_TODO)}</div>'
        f'<form method="post" action="{_esc(base)}/uninstall">'
        '<div class="row"><label class="row-info" for="uninstall-delete-confirm">'
        '<span class="row-title">再次确认</span><span class="row-key">delete_data</span></label>'
        '<div class="row-control"><label><input type="checkbox" name="confirm" value="1"> '
        "我确认要彻底删除该应用的可恢复数据</label></div></div>"
        '<button type="submit" class="btn danger" disabled>删除数据（不可恢复）</button>'
        "</form></div>"
    )
    parts.append(
        '<div class="hint">可用的替代操作：回退到上一修订（保留数据，见应用详情页）。</div>'
    )
    parts.append("</fieldset>")
    return "".join(parts)
