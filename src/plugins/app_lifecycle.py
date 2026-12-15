"""3.0 托管模式的应用卸载与数据治理（§6.4「主版本的公开行为变化」）。

契约源：``/storage/emulated/0/3.0.0.txt`` §6.4 末尾「从 2.x 迁移」段与
「主版本的公开行为变化」段（转引自 ``docs/3.0/design.md`` §0 总则）。

「主版本的公开行为变化」四句逐条映射：

1. **「默认『卸载』移除运行部署、撤销授权并保留可恢复的数据」**
   → :meth:`ManagedLifecycle.uninstall`（``keep_data=True`` 为默认）：经注入回调
   停止运行实例（``stop_deployment``）并等待在途（``count_inflight`` +
   ``DeploymentEngine.await_inflight``）；撤销授权（绑定与权限快照记入 revocation，
   活动部署标记为 ``rolled_back``，引擎 ``gate``/``is_active`` 随即拒绝放行）；
   组件 ``data/``、``storage/``、KV 与草稿**保留原位**；导出恢复点到
   ``<data_dir>/backups/<app_id>/``。
2. **「需要彻底清理时，管理员另选『删除数据』」**
   → ``uninstall(..., keep_data=False)``：**先成功导出恢复点才允许删除**（删除
   不可逆，恢复点导出失败一律拒绝删除，数据保持原状）；删除 ``apps/<app_id>``
   组件目录、``storage/<app_id>``、``webui/<app_id>`` 上传、
   ``settings.db.plugin_kv`` 归属行与各修订候选目录（``candidates/<deployment_id>``）。
3. **「同 ID 的新来源也要重新批准」**
   → :meth:`ManagedLifecycle.check_resubscription`：与该应用上次批准的来源指纹
   （自管表 ``app_source_fingerprints``，由 :meth:`record_source_approval` 在
   管理员批准来源时登记）比对，不一致即 ``requires_approval=True`` 并给出差异提示。
4. **「数据恢复须明确选择原部署」**
   → :meth:`ManagedLifecycle.restore`：必须传 ``confirm``（等于目标 deployment_id
   或其 sha256 摘要，防误操作）；列出该修订的数据快照引用与受影响写入，
   **已发到 QQ 的消息原样展示、永不重发**。

§6.4 第 4 条「已发到 QQ 的消息记入操作记录，恢复时不自动重发」：恢复结果把
ops_log 中的 ``outbound_messages`` 原样列出（``must_not_resend=True``）。本模块
**没有任何发送回调/通道**（进程控制之外不注入任何外部能力），结构上不可能重发。

依赖边界（硬门禁）：本模块**零 import** ``manager`` / ``runtime``；进程控制全部经
注入协议 :class:`LifecycleRuntimeControl`。对已交付模块只复用其公开 API：
``DeploymentEngine``（``load_active`` / ``await_inflight`` / ``read_inventory`` /
``candidate_dir`` / ``unfreeze`` 及 ``store`` 的部署/绑定/权限/ops 读写）、
``app_inventory``（``build_inventory`` / ``export_restore_point``）、
``app_deploy_state``（``new_op_id``）。本模块在 apps.db 新增**两张自管表**
（``app_lifecycle_state`` / ``app_source_fingerprints``，不改既有表结构），并以独立
连接向 ``ops_log`` 写入新 kind（``uninstall`` / ``restore``——ops_log.kind 列无 CHECK
约束，``store.begin_op`` 的 Python 白名单不覆盖这两个生命周期动作）。

托管应用的数据布局（[INFERENCE] 本模块定义，沿用 app_deploy_plan.build_inventory
的归属约定 ``storage/<app_id>`` / ``webui/<app_id>`` / ``plugin_kv`` 归属行）::

    <data_dir>/apps/<app_id>/<component>/     组件主目录（manifest.json + data/ + 草稿，data 保留原位）
    <data_dir>/storage/<app_id>/、<data_dir>/webui/<app_id>/   集中存储 / WebUI 上传
    <data_dir>/candidates/<deployment_id>/    各修订候选目录（含 inventory.json 数据记账）
    <data_dir>/backups/<app_id>/              恢复点输出目录（app_inventory.export_restore_point）

状态迁移表（文字）::

    active ──uninstall(keep_data=True)──> uninstalled(数据保留原位) ──restore(confirm)──> active
          └──uninstall(keep_data=False)──────────> purged（数据已删，恢复被拒绝）

幂等：对同应用重复 ``uninstall(keep_data=True)`` 返回 ``already_uninstalled``
（不报错、不重复停、不重复删）；对已卸载应用再调用 ``uninstall(keep_data=False)``
即执行显式「删除数据」并把状态推进到 ``purged``。

证据等级：[CODE] tests/test_app_lifecycle.py（临时目录 + 真实 apps.db/settings.db）；
真机卸载/清理回归（发布验收条件 6）需真机环境，属 BLOCKED BY EXTERNAL DEPENDENCY，
不 FAKE PASS。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from src.plugins.app_deploy import DeploymentEngine
from src.plugins.app_deploy_plan import AffectedWrite
from src.plugins.app_deploy_state import new_op_id
from src.plugins.app_inventory import build_inventory, export_restore_point

__all__ = ["LifecycleError", "LifecycleRuntimeControl", "DataRef", "OutboundMessage",
           "UninstallResult", "RestoreResult", "ResubscribeCheck", "RestorableEntry",
           "ManagedLifecycle"]

logger = logging.getLogger(__name__)

#: 应用/部署 ID 中央校验（与 manager._PLUGIN_ID_RE 同族：id 会拼进文件路径，
#: 须先挡住 ``../`` 越界写法）。
_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")

#: 本模块自管的两张表（建在 apps.db，不改既有表结构）。
_LIFECYCLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_lifecycle_state (
    app_id        TEXT PRIMARY KEY,
    state         TEXT NOT NULL,             -- active|uninstalled|purged
    deployment_id TEXT NOT NULL DEFAULT '',  -- 最近一次卸载/恢复涉及的部署
    data_kept     INTEGER NOT NULL DEFAULT 1,-- 卸载时是否保留数据
    reason        TEXT NOT NULL DEFAULT '',
    revoked       TEXT NOT NULL DEFAULT '{}',-- 撤销的绑定/权限快照（JSON）
    last_op_id    TEXT NOT NULL DEFAULT '',
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS app_source_fingerprints (
    app_id             TEXT PRIMARY KEY,
    source_fingerprint TEXT NOT NULL,        -- 上次批准的来源指纹（包摘要）
    deployment_id      TEXT NOT NULL DEFAULT '',
    approved_at        REAL NOT NULL
);
"""

#: 恢复点输出目录名（相对宿主 data_dir）
_BACKUPS_DIR = "backups"

#: 托管应用组件主目录根名（相对宿主 data_dir）
_APPS_DIR = "apps"

#: 确认摘要长度（sha256(deployment_id) 前 16 位，防误操作）
_CONFIRM_DIGEST_LEN = 16


class LifecycleError(Exception):
    """托管生命周期错误（携带可展示原因）。"""


class LifecycleRuntimeControl(Protocol):
    """运行实例控制协议（注入）：本模块不 import manager/runtime，进程控制全部走这里。

    回调签名表：

    * ``stop_deployment(app_id: str) -> bool`` —— 停止该应用的运行实例并摘掉
      matcher/事件路由；返回是否确有运行实例被停止（False = 本来就没在运行）。
    * ``count_inflight(app_id: str) -> int`` —— 查询该应用当前在途请求/任务数
      （供卸载前等待与操作记录展示；等待本身由
      ``DeploymentEngine.await_inflight`` 完成）。
    """

    def stop_deployment(self, app_id: str) -> bool: ...

    def count_inflight(self, app_id: str) -> int: ...


class _NoopRuntimeControl:
    """缺省实现：无运行实例可停（装配层尚未接线时使用）。"""

    def stop_deployment(self, app_id: str) -> bool:
        return False

    def count_inflight(self, app_id: str) -> int:
        return 0


# ================= 结果模型（可序列化） =================


@dataclass
class DataRef:
    """数据快照引用：``kind`` ∈ file（组件 data/ 或候选 inventory 记账）/ kv / upload。"""

    kind: str
    ref: str            # 相对路径，或 "settings.db.plugin_kv:<plugin_id>"
    sha256: str = ""    # 文件哈希（kv 为空）
    rows: int = 0       # kv 行数
    size: int = 0       # 文件字节数

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class OutboundMessage:
    """已发到 QQ（或其他平台）的消息记录：恢复时原样展示，永不重发。"""

    channel: str
    target: str
    message_id: str
    note: str = ""
    must_not_resend: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UninstallResult:
    """卸载结果（可序列化）：``status`` ∈ uninstalled / purged / already_uninstalled / not_found / already_purged。"""

    app_id: str
    status: str
    ok: bool
    keep_data: bool
    reason: str = ""
    deployment_id: str = ""
    op_id: str = ""
    restore_point_path: str = ""
    runtime_stopped: bool = False
    inflight: int = 0
    bindings_revoked: list = field(default_factory=list)
    permissions_revoked: dict = field(default_factory=dict)
    deleted: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RestoreResult:
    """恢复结果（可序列化）：明确选择的原部署修订 + 数据引用 + 受影响写入。"""
    app_id: str
    deployment_id: str
    revision: int
    status: str = "restored"
    op_id: str = ""
    data_refs: list = field(default_factory=list)
    affected_writes: list = field(default_factory=list)
    outbound_messages: list = field(default_factory=list)
    restore_points: list = field(default_factory=list)
    note: str = "已发的消息只展示不重发；重启运行实例由装配层按本结果执行"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ResubscribeCheck:
    """同 ID 新来源的重新批准检查（可序列化）。"""

    app_id: str
    new_source_fingerprint: str
    last_source_fingerprint: str = ""
    requires_approval: bool = True
    hint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RestorableEntry:
    """可恢复部署修订清单条目（可序列化）。"""

    deployment_id: str
    app_id: str
    revision: int
    status: str
    component_versions: dict = field(default_factory=dict)
    data_refs: list = field(default_factory=list)
    restore_points: list = field(default_factory=list)
    restorable: bool = True
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ================= 托管生命周期 =================


class ManagedLifecycle:
    """托管应用的卸载与数据治理（组合 DeploymentEngine + app_inventory + 注入的运行控制）。

    构造参数全部可注入：``engine``（部署引擎）、``runtime_control``（进程控制协议，
    本模块不 import manager/runtime）、``apps_root`` / ``webui_root``（缺省沿用引擎
    data_dir 下的 ``apps/`` / ``webui/``）、``clock``、``inflight_timeout``。
    """

    def __init__(self, engine: DeploymentEngine, *,
                 runtime_control: LifecycleRuntimeControl | None = None,
                 apps_root: str | None = None,
                 webui_root: str | None = None,
                 clock: Callable[[], float] = time.time,
                 inflight_timeout: float = 30.0):
        self.engine = engine
        self.runtime_control: LifecycleRuntimeControl = runtime_control or _NoopRuntimeControl()
        self.data_dir = engine.data_dir
        self.apps_root = apps_root or os.path.join(self.data_dir, _APPS_DIR)
        self.webui_root = webui_root or os.path.join(self.data_dir, "webui")
        self.backups_root = os.path.join(self.data_dir, _BACKUPS_DIR)
        self._clock = clock
        self.inflight_timeout = float(inflight_timeout)
        self._conn = sqlite3.connect(engine.db_path, timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_LIFECYCLE_SCHEMA)
        self._conn.commit()

    # ================= §6.4 卸载（默认保留数据）/ 删除数据 =================
    def uninstall(self, app_id: str, *, keep_data: bool = True, reason: str = "") -> UninstallResult:
        """卸载托管应用：默认移除运行部署、撤销授权并保留可恢复数据（§6.4 主版本变化第 1/2 句）。

        - ``keep_data=True``（默认）：停运行实例 + 撤销授权 + 数据保留原位 + 导出恢复点；
        - ``keep_data=False``（「删除数据」）：**先导出恢复点再删除**——导出失败则拒绝删除
          （删除不可逆）；删 ``apps/<app_id>``、``storage/<app_id>``、``webui/<app_id>``、
          归属 KV 行与各修订候选目录。

        幂等：重复卸载返回 ``already_uninstalled``（不报错不重复删）；对已卸载应用传
        ``keep_data=False`` 即执行显式「删除数据」。
        """
        app_id = self._require_id(app_id, "应用")
        state = self._load_state(app_id)
        active = self.engine.load_active(app_id)
        if state is None and active is None:
            return UninstallResult(app_id, "not_found", ok=False, keep_data=keep_data, reason=reason)
        if state is not None and state["state"] == "purged":
            return UninstallResult(app_id, "already_purged", ok=False, keep_data=keep_data, reason=reason)
        if state is not None and state["state"] == "uninstalled" and keep_data:
            return UninstallResult(app_id, "already_uninstalled", ok=True, keep_data=True,
                                   reason=reason, deployment_id=state["deployment_id"],
                                   op_id=state["last_op_id"])

        # 恢复（restore）后 state 会回到 active：不能用 first_time 判定是否撤销授权；
        # 只要当前仍有活动部署 / state=active，就必须停实例、等待在途并撤销绑定/权限。
        is_active_state = state is not None and state["state"] == "active"
        if active is not None:
            deployment_id = active.deployment_id
        elif state is not None:
            deployment_id = state["deployment_id"]
        else:
            deployment_id = ""
        needs_revoke = active is not None or state is None or is_active_state
        op_id = self._begin_op(deployment_id, "uninstall",
                               reason=reason or ("删除数据（purge）" if not keep_data else "卸载（保留数据）"))
        try:
            # 删除前置条件：恢复点必须先成功导出（删除不可逆）
            restore_point = self._export_restore_point(app_id)
            runtime_stopped, inflight = False, 0
            if needs_revoke:
                inflight = int(self.runtime_control.count_inflight(app_id))
                runtime_stopped = bool(self.runtime_control.stop_deployment(app_id))
                self.engine.await_inflight(app_id, self.inflight_timeout)
                if active is not None:
                    bindings, permissions = self._revoke_active(active, reason)
                else:
                    bindings, permissions = [], {}
            else:
                revoked = json.loads((state["revoked"] if state is not None else "") or "{}")
                bindings, permissions = revoked.get("bindings", []), revoked.get("permissions", {})

            deleted: dict = {}
            if not keep_data:
                deleted = self._purge_data(app_id)
            new_state = "purged" if not keep_data else "uninstalled"
            self._save_state(app_id, new_state, deployment_id, keep_data, reason,
                             revoked={"bindings": bindings, "permissions": permissions},
                             last_op_id=op_id)
            self._finish_op(op_id, "done", reason=reason, detail={
                "keep_data": keep_data,
                "restore_point": restore_point,
                "runtime_stopped": runtime_stopped,
                "inflight": inflight,
                "bindings_revoked": len(bindings),
                "permissions_revoked": sum(len(v) for v in permissions.values()),
                "deleted": deleted,
            })
            status = "purged" if not keep_data else "uninstalled"
            logger.info("lifecycle_uninstalled app=%s state=%s op=%s", app_id, status, op_id,
                        extra={"event": "lifecycle_uninstalled"})
            return UninstallResult(app_id, status, ok=True, keep_data=keep_data, reason=reason,
                                   deployment_id=deployment_id, op_id=op_id, restore_point_path=restore_point,
                                   runtime_stopped=runtime_stopped, inflight=inflight,
                                   bindings_revoked=bindings, permissions_revoked=permissions, deleted=deleted)
        except Exception as e:  # noqa: BLE001 - 失败路径不吞异常：记 ops log 后重抛
            self._finish_op(op_id, "failed", reason=f"{type(e).__name__}: {e}")
            raise

    # ================= §6.4 恢复（明确选择原部署，不重发） =================
    def restore(self, app_id: str, deployment_id: str, *, confirm: str) -> RestoreResult:
        """恢复到明确选择的原始部署修订（§6.4 主版本变化第 4 句 + 第 4 条末句）。

        - ``confirm`` 必须等于目标 ``deployment_id`` 或其 sha256 摘要（防误操作）；
        - 仅「已卸载但保留数据」（state=uninstalled）的应用可恢复；purged 一律拒绝；
        - 返回该修订的数据快照引用、受影响写入与已发消息（**原样展示、不重发**）。
        """
        app_id = self._require_id(app_id, "应用")
        deployment_id = self._require_id(deployment_id, "部署")
        if not isinstance(confirm, str) or not self._confirm_matches(confirm, deployment_id):
            raise LifecycleError(
                "confirm 不匹配：恢复必须明确选择原部署（传入目标 deployment_id "
                f"{deployment_id} 或其 sha256 摘要），已收到 {confirm!r}")
        state = self._load_state(app_id)
        if state is not None and state["state"] == "purged":
            raise LifecycleError(f"应用 {app_id} 数据已彻底删除（purged），无法恢复；请从外部备份重装")
        cur = state["state"] if state else "none"
        if state is None or cur == "active":
            raise LifecycleError(f"应用 {app_id} 未处于已卸载状态（state={cur}）；恢复已卸载的应用请先"
                                 " uninstall；运行中回到旧修订请使用 DeploymentEngine.rollback")
        dep = self.engine.store.get_deployment(deployment_id)
        if dep is None or dep.app_id != app_id:
            raise LifecycleError(f"部署 {deployment_id} 不属于应用 {app_id}（或不存在）")
        if dep.status not in ("rolled_back", "active"):
            raise LifecycleError(f"部署 {deployment_id} 状态为 {dep.status}，不可恢复")

        op_id = self._begin_op(deployment_id, "restore", reason=f"恢复到修订 r{dep.revision}")
        try:
            now = self._clock()
            current = self.engine.load_active(app_id)
            if current is not None and current.deployment_id != deployment_id:
                current.status = "rolled_back"
                current.superseded_at = now
                current.failure_reason = f"superseded by restore: {deployment_id}"
                self.engine.store.save_deployment(current)
            dep.status = "active"
            dep.activated_at = now
            dep.superseded_at = None
            dep.failure_reason = ""
            self.engine.store.save_deployment(dep)
            self.engine.unfreeze(app_id)
            self._save_state(app_id, "active", deployment_id, True,
                             f"restored to r{dep.revision}", revoked=None, last_op_id=op_id)
            data_refs = self._data_refs(app_id, deployment_id)
            affected = self._affected_writes(deployment_id)
            outbound = self._outbound_messages(deployment_id)
            restore_points = self._restore_points(app_id)
            self._finish_op(op_id, "done", detail={
                "restored_revision": dep.revision,
                "data_refs": [r.to_dict() for r in data_refs],
                "affected_writes": [w.to_dict() for w in affected],
                "outbound_messages": [m.to_dict() for m in outbound],
                "outbound_must_not_resend": True,
                "restore_points": restore_points,
            })
            logger.info("lifecycle_restored app=%s dep=%s op=%s", app_id, deployment_id, op_id,
                        extra={"event": "lifecycle_restored"})
            return RestoreResult(app_id, deployment_id, dep.revision, op_id=op_id, data_refs=[r.to_dict() for r in data_refs],
                                 affected_writes=[w.to_dict() for w in affected],
                                 outbound_messages=[m.to_dict() for m in outbound], restore_points=restore_points)
        except Exception as e:  # noqa: BLE001
            self._finish_op(op_id, "failed", reason=f"{type(e).__name__}: {e}")
            raise

    # ================= §6.4 同 ID 新来源重新批准 =================
    def check_resubscription(self, app_id: str, new_source_fingerprint: str) -> ResubscribeCheck:
        """与该应用上次批准的来源指纹比对：不一致（或无批准记录）→ 需重新批准。"""
        app_id = self._require_id(app_id, "应用")
        row = self._load_fingerprint(app_id)
        if row is None:
            return ResubscribeCheck(app_id, new_source_fingerprint, requires_approval=True,
                                    hint="无已批准来源记录：同 ID 首次来源（或迁移接入）需管理员批准")
        last = row["source_fingerprint"]
        if last == new_source_fingerprint:
            return ResubscribeCheck(app_id, new_source_fingerprint, last_source_fingerprint=last,
                                    requires_approval=False, hint="来源指纹与上次批准一致，无需重新批准")
        return ResubscribeCheck(app_id, new_source_fingerprint, last_source_fingerprint=last,
                                requires_approval=True,
                                hint=f"来源指纹变化：上次批准 {last[:12]}… 本次 {new_source_fingerprint[:12]}…"
                                     "（同 ID 的新来源须重新批准）")

    def record_source_approval(self, app_id: str, source_fingerprint: str, *,
                               deployment_id: str = "") -> None:
        """登记「管理员已批准该来源指纹」（装配层在批准安装/升级来源时调用）。"""
        app_id = self._require_id(app_id, "应用")
        with self._txn():
            self._conn.execute(
                "INSERT INTO app_source_fingerprints (app_id, source_fingerprint, deployment_id, approved_at) "
                "VALUES (?,?,?,?) ON CONFLICT(app_id) DO UPDATE SET "
                "source_fingerprint=excluded.source_fingerprint, deployment_id=excluded.deployment_id, "
                "approved_at=excluded.approved_at",
                (app_id, str(source_fingerprint), str(deployment_id), self._clock()))

    # ================= 可恢复清单（管理页「可恢复到哪个版本」） =================
    def list_restorable(self, app_id: str) -> list[RestorableEntry]:
        """列出可恢复的部署修订（rolled_back / 卸载时退出的旧 active）与各自数据引用、恢复点。"""
        app_id = self._require_id(app_id, "应用")
        state = self._load_state(app_id)
        purged = state is not None and state["state"] == "purged"
        restore_points = self._restore_points(app_id)
        out: list[RestorableEntry] = []
        for dep in self.engine.store.list_deployments(app_id):
            if dep.status == "active" and (state is None or state["state"] != "uninstalled"):
                continue  # 运行中的当前修订不是「可恢复」候选
            if dep.status not in ("rolled_back", "active"):
                continue
            out.append(RestorableEntry(
                deployment_id=dep.deployment_id, app_id=app_id, revision=dep.revision,
                status=dep.status, component_versions=dict(dep.component_versions),
                data_refs=[r.to_dict() for r in self._data_refs(app_id, dep.deployment_id)],
                restore_points=list(restore_points),
                restorable=not purged,
                note=("数据已彻底删除（purged）：条目仅可审计，不可恢复" if purged
                      else "可恢复：数据保留原位，restore 需明确 confirm 该部署"),
            ))
        return out

    def app_state(self, app_id: str) -> dict | None:
        """该应用当前的生命周期状态（供管理页/装配层判定授权是否已撤销）。"""
        app_id = self._require_id(app_id, "应用")
        state = self._load_state(app_id)
        if state is None:
            return None
        revoked = json.loads(state["revoked"] or "{}")
        return {"app_id": app_id, "state": state["state"], "deployment_id": state["deployment_id"],
                "data_kept": bool(state["data_kept"]), "reason": state["reason"],
                "revoked_bindings": revoked.get("bindings", []),
                "revoked_permissions": revoked.get("permissions", {}),
                "last_op_id": state["last_op_id"], "updated_at": state["updated_at"]}

    def close(self) -> None:
        self._conn.close()

    # ================= 内部：撤销 / 删除 / 恢复点 =================
    def _revoke_active(self, active, reason: str) -> tuple[list, dict]:
        """撤销授权：绑定与权限快照记入 revocation，活动部署退出 active（引擎 gate 随即拒绝放行）。"""
        bindings = [dict(b) for b in self.engine.store.list_bindings(active.deployment_id)]
        permissions = {k: list(v) for k, v in self.engine.store.list_permissions(active.deployment_id).items()}
        active.status = "rolled_back"
        active.superseded_at = self._clock()
        active.failure_reason = f"uninstalled: {reason}" if reason else "uninstalled"
        self.engine.store.save_deployment(active)
        logger.info("lifecycle_revoked app=%s dep=%s bindings=%d perms=%d", active.app_id,
                    active.deployment_id, len(bindings), sum(len(v) for v in permissions.values()),
                    extra={"event": "lifecycle_revoked"})
        return bindings, permissions

    def _export_restore_point(self, app_id: str) -> str:
        """导出恢复点（app_inventory 脱敏清单快照）到 ``backups/<app_id>/``：在任何撤销/删除
        **之前**调用（全程只读源数据，只写 backups 目录）；失败即抛 ``LifecycleError``
        ——删除数据的前置条件由此强制成立。"""
        app_dir = Path(self.apps_root) / app_id
        try:
            inventory = build_inventory(app_dir, Path(self.engine.settings_db_path),
                                        Path(self.webui_root))
            path = export_restore_point(inventory, Path(self.backups_root) / app_id)
        except Exception as e:  # noqa: BLE001 - 恢复点导出失败必须可见地失败
            raise LifecycleError(f"恢复点导出失败，卸载/删除被拒绝: {e}") from e
        return str(path)

    def _purge_data(self, app_id: str) -> dict:
        """「删除数据」：组件目录 / 集中存储 / webui 上传 / 归属 KV 行 / 候选目录。

        调用方保证执行前恢复点已成功导出（删除不可逆）。部分失败抛出，状态保持
        ``uninstalled``，管理员可重试（重试是幂等的）。
        """
        deleted: dict = {"app_dir": "", "storage_dir": "", "webui_dir": "", "webui_files": 0,
                         "kv_rows": 0, "candidate_dirs": []}
        for sub, key in ((os.path.join(self.apps_root, app_id), "app_dir"),
                         (os.path.join(self.data_dir, "storage", app_id), "storage_dir"),
                         (os.path.join(self.webui_root, app_id), "webui_dir")):
            if os.path.isdir(sub):
                if key == "webui_dir":
                    deleted["webui_files"] = sum(len(files) for _, _, files in os.walk(sub))
                shutil.rmtree(sub)
                deleted[key] = sub
        deleted["kv_rows"] = self._delete_kv_rows(app_id)
        for dep in self.engine.store.list_deployments(app_id):
            cand = self.engine.candidate_dir(dep.deployment_id)
            if os.path.isdir(cand):
                shutil.rmtree(cand)
                deleted["candidate_dirs"].append(cand)
        logger.info("lifecycle_purged app=%s deleted=%s", app_id, deleted,
                    extra={"event": "lifecycle_purged"})
        return deleted

    def _delete_kv_rows(self, app_id: str) -> int:
        """删除 settings.db.plugin_kv 中归属该应用的行（app_id 与全部组件 id）。"""
        owners = {app_id}
        for dep in self.engine.store.list_deployments(app_id):
            owners.update(dep.component_versions)
        path = self.engine.settings_db_path
        if not os.path.isfile(path):
            return 0
        conn = sqlite3.connect(path, timeout=10.0)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plugin_kv'").fetchone()
            if row is None:
                return 0
            cur = conn.execute(
                f"DELETE FROM plugin_kv WHERE plugin_id IN ({','.join('?' * len(owners))})",
                tuple(owners))
            conn.commit()
            return int(cur.rowcount)
        except sqlite3.Error as e:
            conn.rollback()
            raise LifecycleError(f"删除归属 KV 行失败: {e}") from e
        finally:
            conn.close()

    # ================= 内部：数据引用 / 受影响写入 / 已发消息 =================
    def _data_refs(self, app_id: str, deployment_id: str) -> list[DataRef]:
        """该修订的数据快照引用：候选 inventory 记账（部署时）+ 组件 data/ 现状哈希。"""
        refs: list[DataRef] = []
        inventory = self.engine.read_inventory(deployment_id)
        if inventory:
            for entry in inventory.get("entries", []):
                if entry.get("kind") == "kv":
                    refs.append(DataRef("kv", f"{entry.get('store')}.plugin_kv:{entry.get('plugin_id')}",
                                        rows=int(entry.get("rows", 0))))
                else:
                    refs.append(DataRef(entry.get("kind", "file"), str(entry.get("path", "")),
                                        size=int(entry.get("bytes", 0))))
        app_dir = Path(self.apps_root) / app_id
        if app_dir.is_dir():
            # 单一布局 components/<comp>；同时兼容旧版直接 <comp>/ 布局
            pairs = []
            comps_root = app_dir / "components"
            if comps_root.is_dir():
                for comp in sorted(os.listdir(comps_root)):
                    pairs.append((comp, comps_root / comp / "data",
                                  f"{_APPS_DIR}/{app_id}/components/{comp}/data"))
            for comp in sorted(os.listdir(app_dir)):
                if comp == "components":
                    continue
                pairs.append((comp, app_dir / comp / "data",
                              f"{_APPS_DIR}/{app_id}/{comp}/data"))
            for _comp, data_dir, rel_prefix in pairs:
                if not data_dir.is_dir():
                    continue
                for p in sorted(data_dir.rglob("*")):
                    if p.is_file() and not p.is_symlink():
                        refs.append(DataRef("file", f"{rel_prefix}/{p.relative_to(data_dir)}",
                                            sha256=_sha256(p), size=p.stat().st_size))
        return refs

    def _affected_writes(self, deployment_id: str) -> list[AffectedWrite]:
        """从 ops log + inventory 推导「受影响的新写入」（不导出真实数据）。"""
        writes: list[AffectedWrite] = []
        inventory = self.engine.read_inventory(deployment_id)
        if inventory:
            for entry in inventory.get("entries", []):
                if entry.get("kind") == "kv":
                    detail = f"{entry.get('store')}.plugin_kv {entry.get('plugin_id')} {entry.get('rows')} 行"
                else:
                    detail = f"{entry.get('path')}（{entry.get('bytes', 0)} 字节）"
                writes.append(AffectedWrite(entry.get("kind", "file"), detail))
        for op in self.engine.store.list_ops(deployment_id):
            writes.append(AffectedWrite("op", f"ops_log {op['kind']} attempts={op['attempts']} status={op['status']}"))
            for msg in (op.get("detail") or {}).get("outbound_messages", []):
                writes.append(AffectedWrite(
                    "message",
                    f"已发到 {msg.get('channel')} {msg.get('target')}（message_id={msg.get('message_id')}）",
                    must_not_resend=True))
        return writes

    def _outbound_messages(self, deployment_id: str) -> list[OutboundMessage]:
        """ops_log 中已发消息的原样快照（恢复时展示，不重发）。"""
        out: list[OutboundMessage] = []
        for op in self.engine.store.list_ops(deployment_id):
            for msg in (op.get("detail") or {}).get("outbound_messages", []):
                out.append(OutboundMessage(
                    channel=str(msg.get("channel", "")), target=str(msg.get("target", "")),
                    message_id=str(msg.get("message_id", "")), note=str(msg.get("note", "")),
                    must_not_resend=True))
        return out

    def _restore_points(self, app_id: str) -> list[str]:
        d = Path(self.backups_root) / app_id
        return sorted(str(p) for p in d.glob("restore_point_*.json")) if d.is_dir() else []

    # ================= 内部：自管表与 ops_log =================
    @contextmanager
    def _txn(self):
        """自管连接上的显式事务：BEGIN IMMEDIATE → yield → commit/rollback。"""
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.rollback()
            raise
        else:
            conn.commit()

    def _begin_op(self, deployment_id: str, kind: str, *, reason: str = "") -> str:
        """开启一条生命周期操作记录（op 编号同 ops_log 命名空间：``op_`` + 12 hex）。"""
        op_id = new_op_id()
        with self._txn():
            self._conn.execute(
                "INSERT INTO ops_log (op_id, deployment_id, kind, attempts, status, reason, detail, at) "
                "VALUES (?,?,?,1,'pending',?,'{}',?)",
                (op_id, deployment_id, kind, reason, self._clock()))
        return op_id

    def _finish_op(self, op_id: str, status: str, *, reason: str = "", detail: dict | None = None) -> None:
        with self._txn():
            self._conn.execute("UPDATE ops_log SET status=?, reason=?, detail=? WHERE op_id=?",
                               (status, reason, json.dumps(detail or {}, ensure_ascii=False), op_id))

    def _load_state(self, app_id: str) -> sqlite3.Row | None:
        with self._txn():
            return self._conn.execute("SELECT * FROM app_lifecycle_state WHERE app_id=?", (app_id,)).fetchone()

    def _save_state(self, app_id: str, state: str, deployment_id: str, data_kept: bool,
                    reason: str, *, revoked: dict | None, last_op_id: str = "") -> None:
        payload = json.dumps(revoked or {}, ensure_ascii=False) if revoked is not None else "{}"
        with self._txn():
            self._conn.execute(
                "INSERT INTO app_lifecycle_state (app_id, state, deployment_id, data_kept, reason, "
                "revoked, last_op_id, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(app_id) DO UPDATE SET state=excluded.state, "
                "deployment_id=excluded.deployment_id, data_kept=excluded.data_kept, "
                "reason=excluded.reason, revoked=excluded.revoked, last_op_id=excluded.last_op_id, "
                "updated_at=excluded.updated_at",
                (app_id, state, deployment_id, 1 if data_kept else 0, reason, payload,
                 last_op_id, self._clock()))

    def _load_fingerprint(self, app_id: str) -> sqlite3.Row | None:
        with self._txn():
            return self._conn.execute("SELECT * FROM app_source_fingerprints WHERE app_id=?",
                                      (app_id,)).fetchone()

    # ================= 内部：校验 =================
    @staticmethod
    def _require_id(value: str, label: str) -> str:
        value = str(value or "")
        if not _ID_RE.fullmatch(value):
            raise LifecycleError(f"{label} id 非法: {value!r}（允许 [A-Za-z0-9_][A-Za-z0-9_.-]{{0,63}}）")
        return value

    @staticmethod
    def _confirm_matches(confirm: str, deployment_id: str) -> bool:
        digest = hashlib.sha256(deployment_id.encode("utf-8")).hexdigest()
        return confirm in (deployment_id, digest, digest[:_CONFIRM_DIGEST_LEN])


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
