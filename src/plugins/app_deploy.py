"""应用包的安装计划与部署事务引擎（需求 §6.4「安装、升级和数据恢复」第 1–4 条）。

§6.4 四条与本模块的映射：

1. **生成计划** —— ``build_plan(app_dir, *, active)``：在独立目录检查组件目录 /
   manifest（api_version="1"）/ services.json / 必需接口 / 权限变化 / 剩余空间，
   产出 ``InstallPlan``（steps 供逐步展示，conflicts 供直接展示）。计划带
   ``active_revision_snapshot``，审批后活动版本已变时 ``refresh_diff`` 重算差异。
2. **准备切换** —— ``prepare_switch(plan)``：把应用文件预写到候选目录
   ``candidates/<deployment_id>/`` 并复验，数据（storage / plugin_kv 归属行 /
   webui 上传）**只记账不复制**（``inventory.json``），创建 candidate 状态。
   冻结与在途等待由本模块提供状态机（``freeze_writes`` / ``await_inflight``），
   由外部装配层在适当时机调用。
3. **整组激活** —— ``activate(plan, candidate, *, txn)``：在**一次 SQLite 事务**中
   更新活动修订、数据版本、权限快照和全部绑定，写可重试的操作记录；宿主只向新修订
   放行（``is_active``），重启只按已提交活动记录恢复（``load_active``）。
4. **按数据情况回退** —— ``rollback(deployment_id, *, reason)``：候选失败恢复旧实例；
   已正式运行收到新数据时，仅当旧代码能读当前数据（data_version 兼容）才允许直接
   回退，否则需显式 ``allow_data_downgrade=True``；恢复早先快照只列出受影响的
   新写入（ops log + inventory 推导），**已发到 QQ 的消息记入操作记录，恢复时
   永不自动重发**。

循环依赖规避：本模块**不 import** app_spec / installer / manager / runtime；
manifest 与 services 的解析经 ``manifest_parser: Callable[[dict], Any]``、
必需接口判定经 ``interface_resolver: Callable[[dict[str, dict]], list[str]]`` 注入。

状态机转换图（文字）::

    build_plan ──prepare_switch──> candidate ──activate──> active
                                       │                    │
                                       │                 新修订 activate
                                       ▼                    ▼
                                    failed           rolled_back(旧修订)
                                       ▲                    │
                                       └─rollback(候选失败)──┤
                                                rolled_back(当前) ──rollback──> active(旧修订再激活)

证据等级：[CODE] 逻辑由 tests/test_app_deploy.py 覆盖（临时目录 + 真实 sqlite 事务）；
真机升级/回退回归（发布条件 6）需真机环境，属 BLOCKED BY EXTERNAL DEPENDENCY，不 FAKE PASS。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import contextmanager

from src.plugins.app_deploy_plan import (
    INVENTORY_NAME,
    ActivationResult,
    AffectedWrite,
    Clock,
    ComponentChange,
    Conflict,
    InstallPlan,
    InterfaceResolver,
    ManifestParser,
    PermissionDiff,
    PlanStep,
    RollbackResult,
    as_list,
    build_inventory,
    default_interface_resolver,
    default_manifest_parser,
    dir_size,
    field_of,
    safe_rollback,
    write_inventory,
)
from src.plugins.app_deploy_plan import (
    inventory_kv_rows as inventory_kv_rows_fn,
)
from src.plugins.app_deploy_plan import (
    read_inventory as read_inventory_fn,
)
from src.plugins.app_deploy_state import (
    AppDeploymentStore,
    Deployment,
    new_deployment_id,
)
from src.plugins.app_freeze_state import AppFreezeState

__all__ = [
    "AppDeployError",
    "PlanConflictError",
    "FrozenAppError",
    "DataDowngradeError",
    "PlanStep",
    "Conflict",
    "ComponentChange",
    "PermissionDiff",
    "InstallPlan",
    "ActivationResult",
    "RollbackResult",
    "AffectedWrite",
    "DeploymentEngine",
    "default_manifest_parser",
    "default_interface_resolver",
]

_APP_MANIFEST_NAME = "flowerie.app.json"
_MIN_FREE_BYTES = 16 * 1024 * 1024  # 剩余空间下限（16MB），冲突即拒绝
#: 应用/组件 ID 中央校验（与 app_spec / app_check 同形；ID 会拼进文件路径，禁绝对路径与 ../）
_APP_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_COMPONENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SERVICE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")


class AppDeployError(Exception):
    """部署引擎错误（携带可展示原因）。"""


class PlanConflictError(AppDeployError):
    """计划存在冲突，拒绝进入准备切换。"""

    def __init__(self, conflicts: list["Conflict"]):
        self.conflicts = list(conflicts)
        super().__init__("; ".join(str(c) for c in conflicts) or "安装计划存在冲突")


class FrozenAppError(AppDeployError):
    """应用写入已冻结或修订非活动，宿主拒绝该写入/放行。"""


class DataDowngradeError(AppDeployError):
    """回退目标的数据版本高于旧代码可读版本，且未显式允许降级。"""


# ---------- 引擎 ----------
class DeploymentEngine:
    """部署事务引擎：apps.db + candidates/ 目录 + 冻结状态机。

    构造参数全部可注入：``data_dir``（宿主数据目录，apps.db 与 candidates/ 建在其下）、
    ``manifest_parser`` / ``interface_resolver``（避免 import app_spec）、
    ``min_free_bytes``（剩余空间下限）、``clock``（可注入时钟，便于测试）。
    """

    def __init__(self, data_dir: str, *,
                 manifest_parser: ManifestParser = default_manifest_parser,
                 interface_resolver: InterfaceResolver = default_interface_resolver,
                 min_free_bytes: int = _MIN_FREE_BYTES,
                 settings_db_path: str | None = None,
                 clock: Clock = time.time):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "apps.db")
        self.settings_db_path = settings_db_path or os.path.join(self.data_dir, "settings.db")
        self.candidates_root = os.path.join(self.data_dir, "candidates")
        os.makedirs(self.candidates_root, exist_ok=True)
        self.store = AppDeploymentStore(self.db_path, clock=clock)
        self._parse = manifest_parser
        self._resolve = interface_resolver
        self.min_free_bytes = int(min_free_bytes)
        self._clock = clock
        self._frozen = AppFreezeState()

    # ==================== §6.4 第 1 条：生成计划 ====================
    def build_plan(self, app_dir: str, *, active: Deployment | None = None,
                   manifest_parser: ManifestParser | None = None,
                   interface_resolver: InterfaceResolver | None = None) -> InstallPlan:
        """独立目录检查全部组件/接口/权限变化/剩余空间，产出 InstallPlan。

        传入最新 ``active`` 时自动以它为基准计算权限差异，并把
        ``active.revision`` 记为 ``active_revision_snapshot``。
        """
        parse = manifest_parser or self._parse
        resolve = interface_resolver or self._resolve
        app_dir = os.path.abspath(app_dir)
        plan = InstallPlan(
            app_id=os.path.basename(app_dir.rstrip("/")) or "unknown",
            app_dir=app_dir,
            deployment_id=new_deployment_id(),
            component_versions={},
            bindings=[],
            permissions=PermissionDiff(),
            permissions_snapshot={},
            created_at=self._clock(),
            active_revision_snapshot=active.revision if active else None,
        )
        manifest = self._check_app_manifest(app_dir, plan)
        if manifest is not None:
            self._check_components(app_dir, plan, manifest, parse)
            self._check_interfaces(plan, resolve)
            self._diff_permissions(plan, active)
        self._check_disk(plan)
        return plan

    def refresh_diff(self, plan: InstallPlan, *, active: Deployment | None) -> InstallPlan:
        """审批后活动版本已变时重算差异：原地更新 snapshot 与权限差异并返回该计划。"""
        plan.active_revision_snapshot = active.revision if active else None
        self._diff_permissions(plan, active)
        for step in plan.steps:
            if step.kind == "check_permissions":
                step.detail = f"基准修订 r{plan.active_revision_snapshot}"
        return plan

    # ---------- 计划检查（各 ≤40 行） ----------
    def _check_app_manifest(self, app_dir: str, plan: InstallPlan) -> dict | None:
        step = PlanStep("check_app_manifest", _APP_MANIFEST_NAME, "解析应用清单", "pending")
        plan.steps.append(step)
        path = os.path.join(app_dir, _APP_MANIFEST_NAME)
        data = self._load_json(path)
        if data is None:
            plan.conflicts.append(Conflict("app_manifest", _APP_MANIFEST_NAME, "缺失或不是合法 JSON"))
            step.status, step.detail = "done", "失败：缺失或非法 JSON"
            return None
        try:
            parsed = self._parse(data)
        except Exception as e:  # noqa: BLE001 - 解析失败记为冲突，不吞异常细节
            plan.conflicts.append(Conflict("app_manifest", _APP_MANIFEST_NAME, f"解析失败: {e}"))
            step.status, step.detail = "done", "失败：解析异常"
            return None
        fmt = field_of(parsed, "format")
        if fmt != 1:
            plan.conflicts.append(Conflict("app_manifest", _APP_MANIFEST_NAME, f"format={fmt!r}，仅支持 1"))
            step.status, step.detail = "done", "失败：format 不支持"
            return None
        raw_id = str(field_of(parsed, "id") or plan.app_id)
        if not _APP_ID_RE.fullmatch(raw_id):
            plan.conflicts.append(Conflict("app_manifest", _APP_MANIFEST_NAME,
                                           f"应用 id 非法: {raw_id!r}"))
            step.status, step.detail = "done", "失败：app id 非法"
            return parsed
        plan.app_id = raw_id
        raw_bindings = field_of(parsed, "bindings", [])
        if raw_bindings is None:
            raw_bindings = []
        if isinstance(raw_bindings, tuple):
            raw_bindings = list(raw_bindings)
        if not isinstance(raw_bindings, list):
            plan.conflicts.append(Conflict("app_manifest", "bindings", "bindings 必须是数组"))
            raw_bindings = []
        try:
            dv = int(field_of(parsed, "data_version", 1) or 1)
            if dv < 1:
                raise ValueError("data_version 必须 >= 1")
        except (TypeError, ValueError) as e:
            plan.conflicts.append(Conflict("app_manifest", "data_version", f"data_version 非法: {e}"))
            dv = 1
        plan.data_version = dv
        comps = field_of(parsed, "components")
        if not isinstance(comps, dict) or not comps:
            plan.conflicts.append(Conflict("app_manifest", _APP_MANIFEST_NAME, "components 为空或非对象"))
            step.status, step.detail = "done", "失败：components 为空"
            plan.component_versions = {}
            return parsed
        validated_comps = {}
        bad_comps = 0
        for k, v in comps.items():
            cid = str(k)
            if not _COMPONENT_ID_RE.fullmatch(cid):
                plan.conflicts.append(Conflict("app_manifest", f"components.{cid}",
                                               f"组件 id 非法: {cid!r}"))
                bad_comps += 1
                continue
            validated_comps[cid] = str(v)
        plan.component_versions = validated_comps
        plan.bindings = self._validate_bindings(raw_bindings, plan)
        if bad_comps:
            step.status, step.detail = "done", f"失败：{bad_comps} 个组件 id 非法"
            return parsed
        step.status, step.detail = "done", f"app={plan.app_id} 组件 {len(plan.component_versions)}"
        return parsed

    def _validate_bindings(self, raw_bindings: list, plan: InstallPlan) -> list:
        """默认宽松解析器也校验绑定字段与组件引用，拒绝越界/伪造字段。"""
        out = []
        for i, raw in enumerate(raw_bindings):
            if not isinstance(raw, dict) and hasattr(raw, "consumer"):
                raw = {k: getattr(raw, k, None)
                       for k in ("consumer", "alias", "service", "major", "provider")}
            if not isinstance(raw, dict):
                plan.conflicts.append(Conflict("app_manifest", f"bindings[{i}]", "绑定必须是对象"))
                continue
            consumer = str(raw.get("consumer") or "")
            provider = str(raw.get("provider") or raw.get("provider_component") or "")
            alias = str(raw.get("alias") or "")
            service = str(raw.get("service") or "")
            major_raw = raw.get("major", 1)
            bad = []
            if not _COMPONENT_ID_RE.fullmatch(consumer) or consumer not in plan.component_versions:
                bad.append("consumer")
            if not _COMPONENT_ID_RE.fullmatch(provider) or provider not in plan.component_versions:
                bad.append("provider")
            if not _ALIAS_RE.fullmatch(alias):
                bad.append("alias")
            if not _SERVICE_RE.fullmatch(service):
                bad.append("service")
            try:
                major = int(major_raw)
                if major < 1:
                    raise ValueError
            except (TypeError, ValueError):
                major = 0
                bad.append("major")
            if bad:
                plan.conflicts.append(Conflict(
                    "app_manifest", f"bindings[{i}]",
                    f"字段非法: {', '.join(bad)}"))
                continue
            out.append({"consumer": consumer, "alias": alias, "service": service,
                        "major": major, "provider": provider})
        return out

    @staticmethod
    def _component_dir(app_dir: str, comp: str) -> str | None:
        """解析组件目录（单一布局 components/<comp>，兼容旧版 <comp>），并确保在应用目录内。"""
        if not _COMPONENT_ID_RE.fullmatch(str(comp or "")):
            return None
        root = os.path.realpath(app_dir)
        for base in (os.path.join(root, "components", comp), os.path.join(root, comp)):
            real = os.path.realpath(base)
            if real != root and not real.startswith(root + os.sep):
                return None
            if os.path.isdir(real):
                return real
        default = os.path.join(root, "components", comp)
        real = os.path.realpath(default)
        if real != root and not real.startswith(root + os.sep):
            return None
        return default

    def _check_components(self, app_dir: str, plan: InstallPlan, manifest,
                          parse: ManifestParser) -> None:
        step = PlanStep("check_components", "components/*", "逐组件校验目录与清单", "pending")
        plan.steps.append(step)
        entry = field_of(manifest, "entry_component", "")
        bad = 0
        for comp, _version in plan.component_versions.items():
            comp_dir = self._component_dir(app_dir, comp)
            if comp_dir is None or not os.path.isdir(comp_dir):
                plan.conflicts.append(Conflict("missing_component", comp, "组件目录不存在"))
                bad += 1
                continue
            mpath = os.path.join(comp_dir, "manifest.json")
            data = self._load_json(mpath)
            if data is None:
                plan.conflicts.append(Conflict("manifest", comp, "manifest.json 缺失或不是合法 JSON"))
                bad += 1
                continue
            try:
                parsed = parse(data)
            except Exception as e:  # noqa: BLE001
                plan.conflicts.append(Conflict("manifest", comp, f"清单解析失败: {e}"))
                bad += 1
                continue
            mid = field_of(parsed, "id")
            if mid is not None and str(mid) != comp:
                plan.conflicts.append(Conflict(
                    "manifest", comp, f"manifest.id={mid!r} 与组件名 {comp!r} 不一致"))
                bad += 1
                continue
            api = field_of(parsed, "api_version")
            if str(api) != "1":
                plan.conflicts.append(Conflict("manifest", comp, f"api_version={api!r}，仅支持 \"1\""))
                bad += 1
            perms = as_list(field_of(parsed, "permissions"))
            plan.permissions_snapshot[comp] = [str(p) for p in perms]
            spath = os.path.join(comp_dir, "services.json")
            if os.path.isfile(spath):
                sdata = self._load_json(spath)
                if sdata is None:
                    plan.conflicts.append(Conflict("services", comp, "services.json 不是合法 JSON"))
                    bad += 1
        if not entry or entry not in plan.component_versions:
            plan.conflicts.append(Conflict("entry_component", str(entry), "入口组件未在 components 中声明"))
            bad += 1
        step.status = "done"
        step.detail = f"检查 {len(plan.component_versions)} 个组件，冲突 {bad}" if bad else "全部通过"
        plan.required_bytes = dir_size(app_dir) * 2  # 候选复制 + 旧版本并存

    def _check_interfaces(self, plan: InstallPlan, resolve: InterfaceResolver) -> None:
        step = PlanStep("check_interfaces", "services", "必需接口由提供方覆盖", "pending")
        plan.steps.append(step)
        services: dict[str, dict] = {}
        for comp in plan.component_versions:
            comp_dir = self._component_dir(plan.app_dir, comp)
            if comp_dir is None:
                continue
            spath = os.path.join(comp_dir, "services.json")
            if os.path.isfile(spath):
                data = self._load_json(spath)
                if data is not None:
                    try:
                        services[comp] = self._parse(data)
                    except Exception:  # noqa: BLE001 - 解析失败已在组件检查中记冲突
                        services[comp] = {}
        try:
            unmet = resolve(services)
        except Exception as e:  # noqa: BLE001
            unmet = [f"接口解析器异常: {e}"]
        for item in unmet or []:
            plan.conflicts.append(Conflict("interface", "services", str(item)))
        step.status = "done"
        step.detail = "全部满足" if not unmet else f"{len(unmet)} 项未满足"

    def _diff_permissions(self, plan: InstallPlan, active: Deployment | None) -> None:
        """与活动版本的 component_versions 比对，列出新增/移除/变更（§6.3 权限和归属）。"""
        kind = "check_permissions"
        step = next((s for s in plan.steps if s.kind == kind), None)
        if step is None:
            step = PlanStep(kind, "permissions", "与活动版本比对权限变化", "pending")
            plan.steps.append(step)
        old = dict(active.component_versions) if active else {}
        new = dict(plan.component_versions)
        diff = PermissionDiff()
        for comp in sorted(set(new) | set(old)):
            snap = plan.permissions_snapshot.get(comp, [])
            if comp in old and comp not in new:
                diff.removed.append(ComponentChange(comp, "removed", old_version=old[comp]))
            elif comp not in old and comp in new:
                diff.added.append(ComponentChange(comp, "added", new_version=new[comp], permissions=snap))
            elif str(old[comp]) != str(new[comp]):
                diff.changed.append(ComponentChange(comp, "changed", old[comp], new[comp], snap))
        plan.permissions = diff
        step.status = "done" if active else "skipped"
        step.detail = (f"新增 {len(diff.added)} 移除 {len(diff.removed)} 变更 {len(diff.changed)}"
                       f"（基准 r{active.revision if active else 0}）")

    def _check_disk(self, plan: InstallPlan) -> None:
        step = PlanStep("check_disk", "candidates/", "剩余空间检查", "pending")
        plan.steps.append(step)
        try:
            free = shutil.disk_usage(self.candidates_root).free
        except OSError as e:
            plan.conflicts.append(Conflict("disk", "candidates/", f"无法读取磁盘信息: {e}"))
            step.status, step.detail = "done", "失败：无法读取磁盘"
            return
        need = plan.required_bytes + self.min_free_bytes
        if free < need:
            plan.conflicts.append(
                Conflict("disk", "candidates/",
                         f"剩余空间不足（free={free} < need={need}）"))
            step.status, step.detail = "done", "失败：空间不足"
            return
        step.status, step.detail = "done", f"free={free} need={need}"

    # ==================== §6.4 第 2 条：准备切换 ====================
    def prepare_switch(self, plan: InstallPlan, *, source_dir: str | None = None) -> Deployment:
        """预写并复验全部候选文件 → 创建 candidate 状态（落盘幂等）。

        复制内容：应用包文件（``candidates/<id>/app/``）。
        记账不复制：storage / plugin_kv 归属行 / webui 上传 / 配置覆盖层
        （``candidates/<id>/inventory.json``）。
        """
        if not plan.ok:
            raise PlanConflictError(plan.conflicts)
        src = os.path.abspath(source_dir or plan.app_dir)
        if not os.path.isdir(src):
            raise AppDeployError(f"应用目录不存在: {src}")
        candidate_dir = self.candidate_dir(plan.deployment_id)
        app_copy = os.path.join(candidate_dir, "app")
        os.makedirs(candidate_dir, exist_ok=True)
        plan.steps.append(PlanStep("copy_files", candidate_dir, "复制应用文件到候选目录", "pending"))
        shutil.copytree(src, app_copy, dirs_exist_ok=True)
        self._verify_copy(src, app_copy, plan)
        plan.steps.append(PlanStep("write_inventory", INVENTORY_NAME, "盘点归属数据（只记账）", "pending"))
        inventory = build_inventory(self.data_dir, plan, self.settings_db_path)
        write_inventory(candidate_dir, inventory)
        for step in plan.steps:
            if step.kind == "write_inventory":
                step.status = "done"
        deployment = Deployment(
            deployment_id=plan.deployment_id,
            app_id=plan.app_id,
            # 幂等：同一计划重复 prepare 时复用已分配的修订号
            revision=(self.store.get_deployment(plan.deployment_id).revision
                      if self.store.get_deployment(plan.deployment_id) is not None
                      else self.store.next_revision(plan.app_id)),
            status="candidate",
            component_versions=dict(plan.component_versions),
            data_version=plan.data_version,
        )
        self.store.save_deployment(deployment)
        plan.steps.append(PlanStep("create_candidate", deployment.deployment_id,
                                   f"候选修订 r{deployment.revision}", "done"))
        return deployment

    def candidate_dir(self, deployment_id: str) -> str:
        return os.path.join(self.candidates_root, deployment_id)

    def _verify_copy(self, src: str, app_copy: str, plan: InstallPlan) -> None:
        """在候选副本上复验每个组件清单（镜像 installer 的解包后校验风格）。"""
        for comp in plan.component_versions:
            copied_dir = self._component_dir(app_copy, comp)
            if copied_dir is None:
                shutil.rmtree(self.candidate_dir(plan.deployment_id), ignore_errors=True)
                raise AppDeployError(f"候选副本校验失败：{comp} 组件目录越界")
            copied = os.path.join(copied_dir, "manifest.json")
            data = self._load_json(copied)
            if data is None:
                shutil.rmtree(self.candidate_dir(plan.deployment_id), ignore_errors=True)
                raise AppDeployError(f"候选副本校验失败：{comp}/manifest.json 缺失或非法")
            try:
                parsed = self._parse(data)
            except Exception as e:  # noqa: BLE001
                shutil.rmtree(self.candidate_dir(plan.deployment_id), ignore_errors=True)
                raise AppDeployError(f"候选副本校验失败：{comp}: {e}") from e
            if str(field_of(parsed, "api_version")) != "1":
                shutil.rmtree(self.candidate_dir(plan.deployment_id), ignore_errors=True)
                raise AppDeployError(f"候选副本校验失败：{comp} api_version 非 \"1\"")
        for step in plan.steps:
            if step.kind == "copy_files":
                step.status = "done"

    # ---------- inventory：只记账不复制数据 ----------
    def read_inventory(self, deployment_id: str) -> dict | None:
        """读取候选目录下的 inventory.json（不存在返回 None）。"""
        return read_inventory_fn(self.candidates_root, deployment_id)

    def inventory_kv_rows(self, plan: InstallPlan, settings_db_path: str | None = None) -> list[dict]:
        """只读清点 settings.db.plugin_kv 归属行（公开 API，便于上层预览）。"""
        return inventory_kv_rows_fn(plan, settings_db_path or self.settings_db_path)

    # ==================== §6.4 第 3 条：整组激活 ====================
    def activate(self, plan: InstallPlan, candidate: Deployment, *,
                 txn: sqlite3.Connection | None = None) -> ActivationResult:
        """一次 SQLite 事务提交整组激活；重复调用幂等（already_active 短路）。

        ``txn`` 为注入连接（典型用法：宿主或测试代理.Proxy）。引擎在该连接上
        自管 ``BEGIN IMMEDIATE`` / commit / rollback —— **一次事务、整组提交**，
        中途异常全部回滚，绝不产生混合状态；操作记录的开启/收尾在事务之外以
        自动提交方式落盘，保证中断重试时 attempts 计数可见。
        """
        self._assert_candidate(plan, candidate)
        if self.store.is_active(candidate.deployment_id):
            # 幂等短路：不新建/不复用 done 操作，保留原 detail（outbound_messages）与 attempts
            existing_op = self.store.latest_op(candidate.deployment_id, "activate")
            return ActivationResult(
                candidate, str(existing_op["op_id"]) if existing_op else "",
                self.store.load_active(candidate.app_id), already_active=True,
                attempts=int(existing_op["attempts"]) if existing_op else 0)
        op_id = self.store.begin_op(candidate.deployment_id, "activate")
        prev = self.store.load_active(candidate.app_id)
        if prev is not None and prev.revision >= candidate.revision:
            self.store.finish_op(op_id, "failed", reason=f"修订倒退 r{prev.revision} >= r{candidate.revision}")
            raise AppDeployError(f"候选修订 r{candidate.revision} 不高于活动修订 r{prev.revision}")
        activated = Deployment(
            deployment_id=candidate.deployment_id,
            app_id=candidate.app_id,
            revision=candidate.revision,
            status="active",
            component_versions=dict(candidate.component_versions),
            data_version=candidate.data_version,
            activated_at=self._clock(),
        )
        conn = txn if txn is not None else self.store.connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._commit_activation(plan, activated, prev, conn)
            conn.commit()
        except Exception as e:  # noqa: BLE001 - 失败路径不吞异常：回滚后记 ops log 再重抛
            safe_rollback(conn)
            try:
                self.store.finish_op(op_id, "failed", reason=f"{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001 - ops log 是次要记录，不掩盖原始失败原因
                pass
            raise
        self.store.finish_op(op_id, "done", detail={
            "previous_revision": prev.revision if prev else None,
            "data_version": activated.data_version,
            "permission_diff": plan.permissions.as_list(),
        })
        self.unfreeze(candidate.app_id)  # 新修订就绪：恢复该应用的写入放行
        return ActivationResult(activated, op_id, prev, attempts=self._attempts(op_id))

    def _commit_activation(self, plan: InstallPlan, activated: Deployment,
                           prev: Deployment | None, conn: sqlite3.Connection) -> None:
        """单事务内更新活动修订、数据版本、权限和全部绑定（§6.4 第 3 条）。"""
        if prev is not None:
            prev.superseded_at = self._clock()
            prev.status = "rolled_back"
            self.store.save_deployment(prev, conn=conn)
        self.store.save_deployment(activated, conn=conn)
        self.store.replace_bindings(activated.deployment_id, plan.bindings, conn=conn)
        self.store.replace_permissions(activated.deployment_id, plan.permissions_snapshot, conn=conn)

    def _assert_candidate(self, plan: InstallPlan, candidate: Deployment) -> None:
        if candidate.deployment_id != plan.deployment_id:
            raise AppDeployError("候选与计划的 deployment_id 不一致")
        if candidate.app_id != plan.app_id:
            raise AppDeployError("候选与计划的 app_id 不一致")
        if candidate.status not in ("candidate", "active"):
            raise AppDeployError(f"候选状态不可激活: {candidate.status}")

    def _attempts(self, op_id: str) -> int:
        op = self.store.get_op(op_id)
        return int(op["attempts"]) if op else 1

    # ==================== §6.4 第 4 条：按数据情况回退 ====================
    def rollback(self, deployment_id: str, *, reason: str,
                 allow_data_downgrade: bool = False) -> RollbackResult:
        """按数据情况回退；已发消息只记账，永不自动重发。"""
        dep = self.store.get_deployment(deployment_id)
        if dep is None:
            raise AppDeployError(f"部署不存在: {deployment_id}")
        if dep.status == "candidate":
            return self._rollback_candidate(dep, reason)
        if dep.status == "active":
            return self._rollback_active(dep, reason, allow_data_downgrade)
        raise AppDeployError(f"部署已终态（{dep.status}），不可回退: {deployment_id}")

    def _rollback_candidate(self, dep: Deployment, reason: str) -> RollbackResult:
        """候选失败：恢复旧实例与旧状态（旧 active 未被提交改动，保持原样）。"""
        op_id = self.store.begin_op(dep.deployment_id, "rollback", reason=reason)
        failed = Deployment(
            deployment_id=dep.deployment_id, app_id=dep.app_id, revision=dep.revision,
            status="failed", component_versions=dict(dep.component_versions),
            data_version=dep.data_version, failure_reason=reason,
        )
        with self.store.transaction() as conn:
            self.store.save_deployment(failed, conn=conn)
        restored = self.store.load_active(dep.app_id)
        self.store.finish_op(op_id, "done", reason=reason, detail={
            "restored_revision": restored.revision if restored else None,
        })
        self.unfreeze(dep.app_id)  # 旧实例恢复服务：解除冻结
        return RollbackResult(
            rolled_back=failed, restored=restored, op_id=op_id,
            affected_writes=self._affected_writes(failed),
        )

    def _rollback_active(self, dep: Deployment, reason: str,
                         allow_data_downgrade: bool) -> RollbackResult:
        """已正式运行的修订回退到上一修订：仅当旧代码能读当前数据时直接回退。"""
        prev = self._previous_revision(dep)
        if prev is None:
            raise AppDeployError(f"应用 {dep.app_id} 没有可回退的上一修订")
        downgrade = int(prev.data_version) < int(dep.data_version)
        if downgrade and not allow_data_downgrade:
            raise DataDowngradeError(
                f"数据版本 r{dep.revision} v{dep.data_version} 高于旧修订 v{prev.data_version}，"
                "旧代码无法读取当前数据；如确认回退需显式 allow_data_downgrade=True")
        op_id = self.store.begin_op(dep.deployment_id, "rollback", reason=reason)
        now = self._clock()
        rolled = Deployment(
            deployment_id=dep.deployment_id, app_id=dep.app_id, revision=dep.revision,
            status="rolled_back", component_versions=dict(dep.component_versions),
            data_version=dep.data_version, superseded_at=now, failure_reason=reason,
        )
        restored = Deployment(
            deployment_id=prev.deployment_id, app_id=prev.app_id, revision=prev.revision,
            status="active", component_versions=dict(prev.component_versions),
            data_version=prev.data_version, activated_at=now,
        )
        with self.store.transaction() as conn:
            self.store.save_deployment(rolled, conn=conn)
            self.store.save_deployment(restored, conn=conn)
        self.store.finish_op(op_id, "done", reason=reason, detail={
            "restored_revision": restored.revision,
            "data_downgrade": downgrade,
        })
        self.unfreeze(dep.app_id)
        return RollbackResult(
            rolled_back=rolled, restored=restored, op_id=op_id,
            data_downgrade=downgrade,
            affected_writes=self._affected_writes(dep),
        )

    def _previous_revision(self, dep: Deployment) -> Deployment | None:
        """上一修订：只回退到曾被取代（rolled_back）的修订，不选失败的候选。"""
        best: Deployment | None = None
        for d in self.store.list_deployments(dep.app_id):
            if d.status == "rolled_back" and d.revision < dep.revision:
                if best is None or d.revision > best.revision:
                    best = d
        return best

    def _affected_writes(self, dep: Deployment) -> list[AffectedWrite]:
        """从 ops log + inventory 推导「受影响的写入记录」（不导出真实数据）。"""
        writes: list[AffectedWrite] = []
        inventory = self.read_inventory(dep.deployment_id)
        if inventory:
            for entry in inventory.get("entries", []):
                if entry.get("kind") == "kv":
                    detail = f"{entry.get('store')}.plugin_kv {entry.get('plugin_id')} {entry.get('rows')} 行"
                else:
                    detail = f"{entry.get('path')}（{entry.get('bytes', 0)} 字节）"
                writes.append(AffectedWrite(entry.get("kind", "file"), detail))
        for op in self.store.list_ops(dep.deployment_id):
            writes.append(AffectedWrite("op", f"ops_log {op['kind']} attempts={op['attempts']} status={op['status']}"))
            for msg in (op.get("detail") or {}).get("outbound_messages", []):
                writes.append(AffectedWrite(
                    "message",
                    f"已发到 {msg.get('channel')} {msg.get('target')}（message_id={msg.get('message_id')}）",
                    must_not_resend=True,
                ))
        return writes

    def note_outbound_message(self, deployment_id: str, *, channel: str, target: str,
                              message_id: str, note: str = "") -> str | None:
        """把「已发到 QQ 的消息」记入操作记录（§6.4 第 4 条）。

        只记账：本引擎**没有任何发送通道**，恢复时也永不自动重发。
        """
        dep = self.store.get_deployment(deployment_id)
        if dep is None or dep.status != "active":
            return None
        op = self.store.latest_op(deployment_id, "activate")
        if op is None:
            return None
        self.store.append_op_detail(op["op_id"], "outbound_messages", {
            "channel": channel, "target": target, "message_id": message_id,
            "note": note, "recorded_at": self._clock(),
        })
        return op["op_id"]

    # ==================== 冻结状态机与在途计数（§6.4 第 2 条） ====================
    def freeze_writes(self, app_id: str) -> None:
        """冻结旧实例的宿主写入（由外部装配层在 prepare_switch 前后调用）。"""
        self._frozen.freeze(app_id)

    def unfreeze(self, app_id: str) -> None:
        self._frozen.unfreeze(app_id)

    def is_frozen(self, app_id: str) -> bool:
        return self._frozen.is_frozen(app_id)

    @contextmanager
    def inflight(self, app_id: str):
        """在途请求记账：宿主处理请求时进入，结束时退出（让在途调用可被等待）。"""
        with self._frozen.inflight(app_id):
            yield

    def await_inflight(self, app_id: str, timeout: float = 30.0) -> bool:
        """让在途调用结束（True）或超时（False）。"""
        return self._frozen.await_inflight(app_id, timeout, self._clock)

    def gate(self, app_id: str, deployment_id: str) -> None:
        """宿主写入放行闸：冻结或修订非活动一律拒绝（旧实例迟到动作被拒）。"""
        if self.is_frozen(app_id):
            raise FrozenAppError(f"应用 {app_id} 写入已冻结（部署切换进行中）")
        if not self.store.is_active(deployment_id):
            raise FrozenAppError(f"部署 {deployment_id} 不是活动修订，拒绝迟到动作")

    # ==================== 恢复入口 ====================
    def load_active(self, app_id: str) -> Deployment | None:
        """重启恢复：只按已提交的活动记录（§6.4 第 3 条）。"""
        return self.store.load_active(app_id)

    def is_active(self, deployment_id: str) -> bool:
        return self.store.is_active(deployment_id)

    def close(self) -> None:
        self.store.close()

    # ---------- 工具 ----------
    @staticmethod
    def _load_json(path: str) -> dict | None:
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None
