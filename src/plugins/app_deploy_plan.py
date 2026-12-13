"""应用部署计划的数据模型与注入回调（需求 §6.4 第 1/2 条）。

本文件承载「生成计划」阶段的纯数据结构：计划步骤、冲突项（直接展示用）、
权限变化对比（新增/移除/变更三类）、激活/回退结果、受影响的写入记录，
以及 ``manifest_parser`` / ``interface_resolver`` 两个注入回调的缺省实现。

解析器与解析器严格层在 ``src/plugins/app_spec``（阶段五另一任务）；本模块只定义
``Callable`` 契约与宽松缺省实现，**不 import app_spec / installer / manager**，
避免循环依赖。

证据等级：[CODE] 单元测试 tests/test_app_deploy.py；真实解析器联调属阶段五集成。
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from src.plugins.app_deploy_state import Deployment

__all__ = [
    "ManifestParser",
    "InterfaceResolver",
    "Clock",
    "PlanStep",
    "Conflict",
    "ComponentChange",
    "PermissionDiff",
    "InstallPlan",
    "ActivationResult",
    "AffectedWrite",
    "RollbackResult",
    "default_manifest_parser",
    "default_interface_resolver",
    "INVENTORY_NAME",
    "build_inventory",
    "inventory_kv_rows",
    "write_inventory",
    "read_inventory",
    "field_of",
    "as_list",
    "service_identity",
    "dir_size",
]

ManifestParser = Callable[[dict], Any]
InterfaceResolver = Callable[[dict[str, dict]], list[str]]
Clock = Callable[[], float]

INVENTORY_NAME = "inventory.json"

# ---------- 计划数据模型 ----------
@dataclass
class PlanStep:
    """计划步骤：kind 为检查/动作类别，status ∈ pending|done|skipped。"""

    kind: str
    target: str
    detail: str = ""
    status: str = "pending"

    def __post_init__(self) -> None:
        if self.status not in ("pending", "done", "skipped"):
            raise ValueError(f"非法步骤状态: {self.status!r}")


@dataclass
class Conflict:
    """冲突项（§6.3「安装页直接列出冲突链」的展示单元）。"""

    kind: str
    target: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.kind}] {self.target}: {self.detail}"


@dataclass
class ComponentChange:
    """权限变化条目：某个组件的新增/移除/版本变更及其声明的权限。"""

    component: str
    change: str  # added|removed|changed
    old_version: str = ""
    new_version: str = ""
    permissions: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.change not in ("added", "removed", "changed"):
            raise ValueError(f"非法变化类型: {self.change!r}")


@dataclass
class PermissionDiff:
    """与活动版本的权限/组件对比（新增/移除/变更三类）。"""

    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    changed: list = field(default_factory=list)

    def as_list(self) -> list[dict]:
        out = []
        for change in (self.added, self.removed, self.changed):
            for c in change:
                out.append({"component": c.component, "change": c.change,
                            "old_version": c.old_version, "new_version": c.new_version,
                            "permissions": list(c.permissions)})
        return out


@dataclass
class InstallPlan:
    """安装计划（§6.4 第 1 条）：steps 逐步展示，conflicts 直接展示。"""

    app_id: str
    app_dir: str
    deployment_id: str
    component_versions: dict
    bindings: list
    permissions: PermissionDiff
    permissions_snapshot: dict
    data_version: int = 1
    steps: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    required_bytes: int = 0
    active_revision_snapshot: int | None = None
    created_at: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def diff_stale(self, active: Deployment | None) -> bool:
        """审批期间活动版本已变 → 差异需要重算（§6.4 第 1 条）。"""
        if active is None:
            return self.active_revision_snapshot is not None
        return active.revision != self.active_revision_snapshot


@dataclass
class ActivationResult:
    """激活结果：already_active=True 表示命中幂等短路（重复提交/中断重试）。"""

    deployment: Deployment
    op_id: str
    previous_active: Deployment | None
    already_active: bool = False
    attempts: int = 1


@dataclass
class AffectedWrite:
    """受影响的写入记录（恢复早先快照时先列出，不导出真实数据）。"""

    kind: str  # file|kv|upload|config_overlay|op|message
    detail: str
    must_not_resend: bool = False

    def to_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail, "must_not_resend": self.must_not_resend}


@dataclass
class RollbackResult:
    rolled_back: Deployment
    restored: Deployment | None
    op_id: str
    affected_writes: list = field(default_factory=list)
    data_downgrade: bool = False


# ---------- 注入回调的缺省实现 ----------
def default_manifest_parser(data: dict) -> dict:
    """宽松 dict 校验：输入必须是 dict（manifest/services 均适用）。

    严格 schema 由 ``src/plugins/app_spec``（阶段五解析器）提供并注入；
    本模块不 import 它，避免循环依赖。
    """
    if not isinstance(data, dict):
        raise ValueError(f"清单必须是 JSON 对象，得到 {type(data).__name__}")
    return data


def default_interface_resolver(services: dict) -> list[str]:
    """宽松必需接口判定：每条 requires 都要被某个组件的 provides 覆盖（主版本一致）。

    ``services`` 是 ``{component_id: 解析后的 services.json}``（缺省解析器即 dict）。
    返回未满足的接口描述列表（空 = 全部满足）。
    """
    provided: dict[str, set[int]] = {}
    for _comp, parsed in services.items():
        for item in as_list(field_of(parsed, "provides")):
            name, major = service_identity(item)
            if name is not None:
                provided.setdefault(name, set()).add(major)
    unmet: list[str] = []
    for comp, parsed in services.items():
        for item in as_list(field_of(parsed, "requires")):
            name, major = service_identity(item)
            if name is None:
                continue
            if name not in provided or major not in provided[name]:
                unmet.append(f"{comp} 需要接口 {name}@{major}，但无组件提供该主版本")
    return unmet




# ---------- 工具 ----------
def safe_rollback(conn: sqlite3.Connection) -> None:
    """事务已损坏时尽力回滚；回滚本身的错误不掩盖原始失败原因。"""
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - 保留原始异常
        pass


def dir_size(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(base, fname))
            except OSError:
                pass
    return total


def field_of(parsed: Any, name: str, default: Any = None) -> Any:
    """从解析结果取字段：兼容 dict 与带属性的对象（解析器可注入任意类型）。"""
    if isinstance(parsed, dict):
        return parsed.get(name, default)
    return getattr(parsed, name, default)


def as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def service_identity(item: Any) -> tuple[str | None, int]:
    name = field_of(item, "service", None) if not isinstance(item, str) else item
    if name is None:
        return None, 0
    major = field_of(item, "major", 1)
    try:
        major = int(major)
    except (TypeError, ValueError):
        major = 1
    return str(name), major


# ---------- inventory：只记账不复制数据（§6.4 第 2 条） ----------
def build_inventory(data_dir: str, plan: InstallPlan, settings_db_path: str) -> dict:
    """盘点该应用的归属数据：storage/ 文件、settings.db.plugin_kv 归属行、webui/ 上传。"""
    entries: list[dict] = []
    entries += _inventory_files(os.path.join(data_dir, "storage", plan.app_id),
                                data_dir, "file")
    entries += _inventory_files(os.path.join(data_dir, "webui", plan.app_id),
                                data_dir, "upload")
    entries += inventory_kv_rows(plan, settings_db_path)
    return {
        "app_id": plan.app_id,
        "deployment_id": plan.deployment_id,
        "data_version": plan.data_version,
        "revision_note": "只记账不复制数据（§6.4 第 2 条）",
        "entries": entries,
    }


def _inventory_files(root: str, data_dir: str, default_kind: str) -> list[dict]:
    out: list[dict] = []
    if not os.path.isdir(root):
        return out
    for base, _dirs, files in os.walk(root):
        for fname in files:
            fp = os.path.join(base, fname)
            try:
                size = os.path.getsize(fp)
            except OSError:
                size = 0
            rel = os.path.relpath(fp, data_dir)
            kind = default_kind
            if default_kind == "file" and rel.replace("\\", "/").split("/")[-1].startswith("config"):
                kind = "config_overlay"
            out.append({"kind": kind, "path": rel, "bytes": size})
    return out


def inventory_kv_rows(plan: InstallPlan, settings_db_path: str) -> list[dict]:
    """只读清点 settings.db.plugin_kv 中归属本应用（app_id 或任一组件）的行。

    以只读连接打开（绝不修改既有库表结构），库或表缺失时返回空。
    """
    owners = {plan.app_id, *plan.component_versions}
    path = os.path.abspath(settings_db_path)
    if not os.path.isfile(path):
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT plugin_id, COUNT(*) AS rows FROM plugin_kv WHERE plugin_id IN "
            f"({','.join('?' * len(owners))}) GROUP BY plugin_id", tuple(owners)).fetchall()
    except sqlite3.Error:
        return []  # 表不存在等：按 0 行记账
    finally:
        conn.close()
    return [{"kind": "kv", "store": "settings.db.plugin_kv",
             "plugin_id": r[0], "rows": int(r[1])} for r in rows]


def write_inventory(candidate_dir: str, inventory: dict) -> None:
    path = os.path.join(candidate_dir, INVENTORY_NAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(inventory, f, ensure_ascii=False, indent=2, sort_keys=True)


def load_json_obj(path: str) -> dict | None:
    """加载 JSON 文件：不存在或非法返回 None。"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_inventory(candidates_root: str, deployment_id: str) -> dict | None:
    path = os.path.join(candidates_root, deployment_id, INVENTORY_NAME)
    if not os.path.isfile(path):
        return None
    return load_json_obj(path)
