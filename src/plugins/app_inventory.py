"""2.x 插件 → 3.0 托管模式的**迁移盘点器**（只读盘点 + 恢复点导出）。

契约源：``/storage/emulated/0/3.0.0.txt`` §6.4「从 2.x 迁移」段与「主版本的公开行为变化」段
（转引自 ``docs/3.0/design.md`` §0 总则）。

§6.4「从 2.x 迁移」逐条映射：

1. **首次启动保留原插件路径、启用状态及已批准权限**
   → :func:`build_inventory` 只读快照 ``settings.db`` 的 ``plugins`` 注册表
     （``enabled`` / ``approved_permissions`` / ``status``），写入
     :attr:`PluginInventoryEntry.manifest`（含 enabled）与
     :attr:`PluginInventoryEntry.approved_permissions`；本模块**不修改**任何插件目录或旧库。
2. **管理员可逐个接入托管模式，先导出恢复点**
   → :func:`export_restore_point` 产出 ``restore_point_<timestamp>.json`` 清单快照，
     供接入前核对与必要时撤销（数据备份由备份流程另行负责，恢复点**不是**数据备份）。
3. **盘点对象：``data/storage/``、``data/config.json``、``settings.db.plugin_kv``、
    其他自建数据文件、``webui/`` 中混放的发布资源与上传文件**
   → :attr:`PluginInventoryEntry.data_files`（``data/`` 全树，含 storage/、config.json 与
     自建文件，逐项 size + sha256）、:attr:`PluginInventoryEntry.kv_rows` /
     :attr:`PluginInventoryEntry.kv_sample_keys`（只读 SELECT，仅键名与计数）、
     :attr:`PluginInventoryEntry.webui_assets`（发布资源 / 上传文件 / 未知 三分类）。
4. **能拿到旧发布包时按文件清单对照，来源不明的文件随原目录完整保留**
   → :attr:`PluginInventoryEntry.source`（release_package / unknown / mixed）按目录内的
     ``release.json`` / 校验和清单逐文件对照；无主文件列入 :attr:`PluginInventoryEntry.notes`
     并标注「随原目录完整保留（不删不动）」——**本模块永不删除或移动任何被盘点文件**。
5. **仍需要相对路径写文件的插件可继续使用原布局**
   → 盘点结果只记录路径，不提议搬迁；``state=kept`` 的插件按原目录保留。
6. **迁移用一份新状态试启动，验收通过后切换**
   → 属于迁移执行器（本阶段之外）的职责；本模块只提供该决策所需的清单与恢复点。

「主版本的公开行为变化」映射：默认「卸载」将移除运行部署、撤销授权并保留可恢复数据；
恢复点快照（启用状态 + 已批准权限 + 数据文件哈希）正是「保留可恢复数据」可核对的最小依据。
同 ID 新来源需重新批准、数据恢复须明确选择原部署 —— 均为迁移执行器的闸门，本模块不代决。

对既有机制的**只读复用清单**：

* ``src.plugins.manifest.PluginManifest.load`` —— **[CODE] import 复用**：
  与 ``PluginManager.discover`` 同一个解析闸门（严格白名单校验，见 ``src/plugins/manifest.py``）。
* ``src.plugins.webui_host.WEBUI_ALLOWED_EXT`` / ``WEBUI_ALLOWED_NAME`` —— **[CODE] import 复用**：
  WebUI 上传文件的扩展名与命名规则（见 ``src/plugins/webui_host.py``），用于上传文件分类。
* 插件目录发现规则（``plugin_root`` 下每个含 ``manifest.json`` 的子目录）—— **[INFERENCE] 自行复刻**：
  ``PluginManager.discover`` 会向 ``settings.db`` **写入**注册行（``upsert_plugin``），
  违反本模块的只读不变式，因此不能直接调用；此处按 ``src/plugins/manager.py``
  ``discover()`` 的同一规则（``os.listdir`` → 子目录 → ``manifest.json`` 存在 →
  ``PluginManifest.load``）只扫描不落库。
* ``plugins`` / ``plugin_kv`` 表结构 —— **[CODE] 常量推导**：DDL 见
  ``src/repositories/settings_repository.py``（``plugins(id, manifest_json, enabled,
  approved_permissions, protection, status, install_source, installed_at, updated_at)``、
  ``plugin_kv(plugin_id, key, value, updated_at, PRIMARY KEY(plugin_id, key))``）。
  本模块按该结构裸 SQL 查询，**不 import** ``SettingsRepository``（其构造会建表/建库，
  对旧库有写风险）。
* WebUI 布局 ``<plugin_root>/<pid>/webui`` —— **[CODE] 常量推导**：见
  ``src/plugins/webui_host.py`` ``plugin_webui_dir()``；静态资源根 ``web_ui.static``
  （默认 ``"static"``）与页面声明 ``web_ui.pages[].file`` 见
  ``src/plugins/manifest.py`` ``_validate_web_ui`` 与 ``src/plugins/webui_loader.py``
  ``static_root()``。
* 旧库只读打开（``sqlite3`` ``mode=ro`` URI）—— **[CODE]** 与 ``src/migration/from_2x.py``
  同一做法。

并发安全：本模块全部操作为只读（文件读取 + ``mode=ro`` SQLite 快照读），不需要锁；
与并发的插件写入方（``SettingsRepository`` 自带互斥锁、插件进程写 ``data/``）之间
最坏情况是读到写入中的一致性漂移（文件被截断时哈希以读到的字节为准并记 errors），
不会破坏任何一方。分页：插件较多时由调用方对 ``InventoryResult.plugins`` 切片后
分别 ``export_restore_point``；本模块不做隐式分块以保持清单原子性。

证据等级：**[CODE]** 复用既有实现/常量；**[INFERENCE]** 从既有行为推导、未直接复用；
**[UNKNOWN]** 不可辨识的来源（无 manifest / 清单对不上），按 §6.4 随原目录保留，不升级为 known。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

from src.plugins.manifest import PluginManifest, PluginManifestError
from src.plugins.webui_host import WEBUI_ALLOWED_EXT, WEBUI_ALLOWED_NAME

logger = logging.getLogger(__name__)

#: 发布包清单文件名（[INFERENCE] 依据 §6.4「能拿到旧发布包时按文件清单对照」约定；
#: 命名沿用常见发布实践，仓库内 installer.py 的安装清单为同族概念）。
RELEASE_MANIFEST_NAMES: frozenset[str] = frozenset({
    "release.json", "checksums", "checksums.txt", "checksums.sha256",
    "CHECKSUMS", "SHA256SUMS", "sha256sums.txt",
})

#: 发布资源默认静态目录（[CODE] 推导自 webui_loader.static_root 的默认值 "static"）
DEFAULT_STATIC_DIR = "static"

#: KV 键名采样上限（§6.4 脱敏要求：只列键名，≤5 个，不含值）
KV_SAMPLE_KEY_LIMIT = 5

#: 流式哈希分块（避免大文件一次性进内存）
_HASH_CHUNK = 1024 * 1024

_SCHEMA_VERSION = 1


# ================= 数据模型 =================


@dataclass
class ManifestSummary:
    """manifest 摘要 + 注册表启用状态（来自 settings.db，只读快照）。"""

    name: str
    version: str
    runtime: str
    permissions: List[str]
    enabled: bool

    @classmethod
    def from_manifest(cls, manifest: PluginManifest, *, enabled: bool) -> "ManifestSummary":
        return cls(
            name=manifest.name,
            version=manifest.version,
            runtime=manifest.runtime,
            permissions=list(manifest.permissions),
            enabled=bool(enabled),
        )


@dataclass
class DataFile:
    """插件数据文件（``data/`` 树：storage/、config.json、其他自建文件）。

    ``rel_path`` 相对插件目录（如 ``data/storage/k1.json``）；
    **不含文件内容**，只有 size 与 sha256 指纹。
    """

    rel_path: str
    size: int
    sha256: str


@dataclass
class WebuiAsset:
    """WebUI 空间内的文件，三分类：

    * ``release`` —— 发布资源：manifest 声明的页面（``web_ui.pages[].file``）
      或静态资源（``web_ui.static``，默认 ``static/``）；
    * ``upload`` —— 上传文件：直接落在 webui 根、命名/扩展名符合
      ``WEBUI_ALLOWED_NAME`` / ``WEBUI_ALLOWED_EXT``（webui_host 的保存规则）；
    * ``unknown`` —— 其余（不符合上传规则的游离文件），按来源不明处理。
    """

    rel_path: str
    size: int
    sha256: str
    category: str


@dataclass
class PluginInventoryEntry:
    """单个插件的盘点结果。

    state:

    * ``kept`` —— 注册表有行（2.x 已登记；§6.4 首次启动保留原路径/启用状态/已批准权限）；
    * ``unmanaged`` —— 有合法 manifest 但注册表无行（手工放入 / discover 未跑过）；
    * ``unknown_source`` —— 无有效 manifest，身份不明；**随原目录完整保留（不删不动）**，
      ``plugin_id`` 退化为目录名并在 ``notes`` 注明。
    """

    plugin_id: str
    dir: str                            # 相对仓库根（= plugin_root.parent；plugin_root 为 <repo>/plugins 时即仓库根）
    manifest: Optional[ManifestSummary] # None = 无有效 manifest（state 必为 unknown_source）
    data_files: List[DataFile]
    kv_rows: int
    kv_sample_keys: List[str]           # 脱敏：仅键名，≤5 个，不含值
    webui_assets: List[WebuiAsset]
    state: str                          # kept | unmanaged | unknown_source
    source: str                         # release_package | unknown | mixed
    notes: List[str]
    approved_permissions: List[str] = field(default_factory=list)
    registry_status: str = ""


@dataclass
class InventoryResult:
    """整次盘点的结果。``restore_point_path`` 由 export_restore_point 回填。"""

    plugins: List[PluginInventoryEntry]
    restore_point_path: Optional[str] = None
    generated_at: float = field(default_factory=time.time)
    errors: List[str] = field(default_factory=list)


# ================= 内部工具（全部只读） =================


def _open_sqlite_ro(db_path: Path) -> Optional[sqlite3.Connection]:
    """以 ``mode=ro`` 只读打开 SQLite；失败返回 None（调用方记 errors，不抛）。"""
    if not db_path.is_file():
        return None
    uri = "file:" + quote(str(db_path.resolve()), safe="/:") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        logger.warning("inventory_open_db_failed path=%s err=%s", db_path, exc)
        return None


def _load_registry(db_path: Path, errors: List[str]) -> Dict[str, Dict[str, Any]]:
    """读 ``plugins`` 注册表（启用状态 / 已批准权限 / 状态）。原样保留，不写库。"""
    conn = _open_sqlite_ro(db_path)
    if conn is None:
        if db_path.is_file():
            errors.append(f"settings.db 无法只读打开：{db_path}")
        else:
            errors.append(f"settings.db 不存在，注册表与 KV 盘点为空：{db_path}")
        return {}
    try:
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(plugins)")}
        if "id" not in columns:
            raise sqlite3.OperationalError("plugins 表缺少 id 列")
        enabled = "enabled" if "enabled" in columns else "0 AS enabled"
        permissions = ("approved_permissions" if "approved_permissions" in columns
                       else "'' AS approved_permissions")
        status = "status" if "status" in columns else "'discovered' AS status"
        rows = conn.execute(
            f"SELECT id, {enabled}, {permissions}, {status} FROM plugins"
        ).fetchall()
        return {
            str(r["id"]): {
                "enabled": bool(r["enabled"]),
                "approved_permissions": [
                    p for p in str(r["approved_permissions"] or "").split(",") if p
                ],
                "status": str(r["status"] or ""),
            }
            for r in rows
        }
    except sqlite3.Error as exc:
        errors.append(f"读取 plugins 注册表失败（按空注册表继续）：{exc}")
        logger.warning("inventory_read_plugins_failed err=%s", exc)
        return {}
    finally:
        conn.close()


def _load_kv_keys(db_path: Path, errors: List[str]) -> Dict[str, List[str]]:
    """读 ``plugin_kv`` 全部键名（**只 SELECT key**，绝不取 value）。按 plugin_id 分组。"""
    conn = _open_sqlite_ro(db_path)
    if conn is None:
        return {}
    try:
        rows = conn.execute("SELECT plugin_id, key FROM plugin_kv").fetchall()
    except sqlite3.Error as exc:
        errors.append(f"读取 plugin_kv 失败（KV 盘点为空）：{exc}")
        logger.warning("inventory_read_kv_failed err=%s", exc)
        conn.close()
        return {}
    conn.close()
    grouped: Dict[str, List[str]] = {}
    for r in rows:
        grouped.setdefault(str(r["plugin_id"]), []).append(str(r["key"]))
    for keys in grouped.values():
        keys.sort()
    return grouped


def _sha256_of(path: Path) -> Optional[str]:
    """流式 sha256；文件在读期间被截断/不可读时返回 None（调用方记 errors）。"""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
                h.update(chunk)
    except OSError as exc:
        logger.warning("inventory_hash_failed path=%s err=%s", path, exc)
        return None
    return h.hexdigest()


def _walk_files(root: Path) -> List[Path]:
    """递归列出普通文件（跟随符号链接的目录不递归，防逃逸）。"""
    found: List[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.listdir(current))
        except OSError:
            continue
        for name in entries:
            p = current / name
            if p.is_symlink():
                # 符号链接本身不入清单（内容归属可能在盘点范围之外）
                continue
            if p.is_dir():
                stack.append(p)
            elif p.is_file():
                found.append(p)
    return found


def _parse_release_checklist(checklist_path: Path) -> Optional[Set[str]]:
    """解析发布清单得到「相对插件目录的文件名集合」。解析不了返回 None。

    支持两种形态（均为 [INFERENCE] 约定）：

    * ``release.json``：``{"files": ["a.py", ...]}`` 或 ``[{"name": "a.py"}, ...]``
      或直接 ``["a.py", ...]``；
    * 校验和文件：每行 ``<hash>  <filename>``（sha256sum 风格）。
    """
    try:
        if checklist_path.suffix == ".json":
            data = json.loads(checklist_path.read_text(encoding="utf-8"))
            names: List[str] = []
            if isinstance(data, dict):
                items = data.get("files", [])
            elif isinstance(data, list):
                items = data
            else:
                return None
            for item in items:
                if isinstance(item, str):
                    names.append(item)
                elif isinstance(item, dict) and isinstance(item.get("name"), str):
                    names.append(item["name"])
                elif isinstance(item, dict) and isinstance(item.get("path"), str):
                    names.append(item["path"])
            return {n for n in names if n}
        names = []
        for line in checklist_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                names.append(parts[1].strip().lstrip("*"))
            elif len(parts) == 1 and parts[0]:
                names.append(parts[0].strip())
        return {n for n in names if n}
    except (OSError, ValueError) as exc:
        logger.warning("inventory_checklist_parse_failed path=%s err=%s", checklist_path, exc)
        return None


def _classify_source(entry_dir: Path, notes: List[str]) -> str:
    """§6.4「按文件清单对照」：release_package / unknown / mixed。

    判定（[INFERENCE] 依据 §6.4 措辞「混合来源标 mixed 并列出无主文件（少于一个清单匹配）」）：

    * 目录里有 release.json / 校验和清单 → 解析清单并逐文件对照：
      命中数 < 1 → ``unknown``（清单对不上，来源不明）；
      有无主文件（清单之外的文件）→ ``mixed``，notes 列出无主文件；
      全部命中 → ``release_package``；
    * 无任何清单 → ``unknown``，notes 注明文件随原目录完整保留。
    """
    checklist_path: Optional[Path] = None
    for name in sorted(RELEASE_MANIFEST_NAMES):
        candidate = entry_dir / name
        if candidate.is_file():
            checklist_path = candidate
            break
    all_files = {
        str(p.relative_to(entry_dir)) for p in _walk_files(entry_dir)
    }
    if checklist_path is not None:
        all_files.discard(str(checklist_path.relative_to(entry_dir)))
    if checklist_path is None:
        notes.append("无发布清单：来源不明，文件随原目录完整保留（不删不动）")
        return "unknown"
    declared = _parse_release_checklist(checklist_path)
    if not declared:
        notes.append(f"发布清单 {checklist_path.name} 无法解析：来源不明，文件随原目录完整保留（不删不动）")
        return "unknown"
    matched = all_files & declared
    unowned = sorted(all_files - declared)
    if len(matched) < 1:
        notes.append(
            f"发布清单 {checklist_path.name} 无任何文件匹配（matched=0）：来源不明，"
            "文件随原目录完整保留（不删不动）"
        )
        return "unknown"
    if unowned:
        preview = ", ".join(unowned[:10])
        more = "" if len(unowned) <= 10 else f" 等 {len(unowned)} 个"
        notes.append(f"混合来源：无主文件（不在清单内）[{preview}{more}]，随原目录完整保留（不删不动）")
        return "mixed"
    return "release_package"


def _scan_data_files(entry_dir: Path, errors: List[str]) -> List[DataFile]:
    """``data/`` 全树（storage/、config.json、其他自建数据文件）。"""
    data_dir = entry_dir / "data"
    if not data_dir.is_dir():
        return []
    result: List[DataFile] = []
    for p in sorted(_walk_files(data_dir)):
        digest = _sha256_of(p)
        if digest is None:
            errors.append(f"数据文件无法读取（跳过哈希）：{p}")
            continue
        result.append(DataFile(
            rel_path=str(p.relative_to(entry_dir)),
            size=p.stat().st_size,
            sha256=digest,
        ))
    return result


def _scan_webui(webui_root: Path, plugin_id: str, dir_name: str,
                manifest: Optional[PluginManifest], notes: List[str]) -> List[WebuiAsset]:
    """webui/ 下该插件空间的分类扫描。布局按 webui_host.plugin_webui_dir：
    ``<webui_root>/<plugin_id>/webui``；plugin_id 与目录名不一致时回退到目录名。
    """
    webui_dir = webui_root / plugin_id / "webui"
    if not webui_dir.is_dir() and plugin_id != dir_name:
        webui_dir = webui_root / dir_name / "webui"
        if webui_dir.is_dir():
            notes.append(f"webui 目录按目录名 {dir_name} 定位（与插件 id {plugin_id} 不一致）")
    if not webui_dir.is_dir():
        return []

    declared: Set[str] = set()
    static_dir = DEFAULT_STATIC_DIR
    if manifest is not None and manifest.web_ui:
        for page in manifest.web_ui.get("pages", []):
            file_rel = page.get("file")
            if isinstance(file_rel, str):
                declared.add(file_rel)
        static_dir = str(manifest.web_ui.get("static") or DEFAULT_STATIC_DIR)

    result: List[WebuiAsset] = []
    for p in sorted(_walk_files(webui_dir)):
        rel = str(p.relative_to(webui_dir))
        if rel in declared or rel.startswith(static_dir + "/") or rel == static_dir:
            category = "release"
        elif ("/" not in rel and WEBUI_ALLOWED_NAME.fullmatch(rel)
              and Path(rel).suffix.lower() in WEBUI_ALLOWED_EXT):
            category = "upload"
        else:
            category = "unknown"
            notes.append(f"webui 游离文件（不符合上传/发布规则）：{rel}，随原目录保留")
        digest = _sha256_of(p)
        if digest is None:
            notes.append(f"webui 文件无法读取（跳过）：{rel}")
            continue
        result.append(WebuiAsset(rel_path=rel, size=p.stat().st_size, sha256=digest, category=category))
    return result


# ================= 公开 API =================


def build_inventory(plugin_root: Path, settings_db: Path, webui_root: Path) -> InventoryResult:
    """只读盘点 2.x 插件目录，输出迁移清单。

    * ``plugin_root``：2.x 插件根（如 ``<repo>/plugins``），其下每个子目录为一个插件；
    * ``settings_db``：2.x ``settings.db``（含 ``plugins`` 注册表与 ``plugin_kv``），以
      ``mode=ro`` 打开，**只 SELECT，永不写**；损坏/缺失记入 ``errors`` 后继续；
    * ``webui_root``：WebUI 空间根，插件空间为 ``<webui_root>/<pid>/webui``
      （见 ``src/plugins/webui_host.py`` ``plugin_webui_dir``）。

    返回 :class:`InventoryResult`。本函数不修改/删除/移动任何被盘点文件，
    不写 ``settings.db``，不注册插件（区别于 ``PluginManager.discover`` 的写行为）。
    """
    result = InventoryResult(plugins=[], generated_at=time.time())
    if not plugin_root.is_dir():
        result.errors.append(f"插件根目录不存在：{plugin_root}")
        return result

    registry = _load_registry(settings_db, result.errors)
    kv_keys = _load_kv_keys(settings_db, result.errors)

    for entry_dir in sorted(plugin_root.iterdir()):
        if not entry_dir.is_dir():
            continue
        dir_name = entry_dir.name
        manifest: Optional[PluginManifest] = None
        manifest_path = entry_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = PluginManifest.load(str(manifest_path))
            except (PluginManifestError, OSError, ValueError) as exc:
                logger.warning("inventory_invalid_manifest dir=%s err=%s", dir_name, exc)
        notes: List[str] = []
        if manifest is None:
            notes.append(
                "无有效 manifest.json：身份不明，该目录随原路径完整保留（不删不动），"
                "plugin_id 退化为目录名"
            )
            plugin_id = dir_name
            state = "unknown_source"
        else:
            plugin_id = manifest.id
            if plugin_id != dir_name:
                notes.append(f"插件 id {plugin_id} 与目录名 {dir_name} 不一致（按 id 归档）")
            state = "kept" if plugin_id in registry else "unmanaged"

        source = _classify_source(entry_dir, notes)
        data_files = _scan_data_files(entry_dir, result.errors)
        webui_assets = _scan_webui(webui_root, plugin_id, dir_name, manifest, notes)

        keys = kv_keys.get(plugin_id, [])
        row = registry.get(plugin_id) or {}
        entry = PluginInventoryEntry(
            plugin_id=plugin_id,
            dir=f"{plugin_root.name}/{dir_name}",
            manifest=(ManifestSummary.from_manifest(manifest, enabled=row.get("enabled", False))
                      if manifest is not None else None),
            data_files=data_files,
            kv_rows=len(keys),
            kv_sample_keys=keys[:KV_SAMPLE_KEY_LIMIT],
            webui_assets=webui_assets,
            state=state,
            source=source,
            notes=notes,
            approved_permissions=list(row.get("approved_permissions", [])),
            registry_status=str(row.get("status", "")),
        )
        result.plugins.append(entry)
        logger.info("inventory_entry id=%s state=%s source=%s data=%d kv=%d webui=%d",
                    entry.plugin_id, entry.state, entry.source,
                    len(entry.data_files), entry.kv_rows, len(entry.webui_assets),
                    extra={"event": "inventory_entry"})
    return result


def export_restore_point(inventory: InventoryResult, out_dir: Path) -> Path:
    """把清单序列化为 ``restore_point_<timestamp>.json`` 恢复点并返回其路径。

    恢复点是**清单快照，不是数据备份**：只含

    * 每个插件的 manifest 摘要（name/version/runtime/permissions）、启用状态与
      **已批准权限快照**（§6.4「保留原插件路径、启用状态及已批准权限」）；
    * KV 行数与 ≤5 个键名（**不含 KV 值**）；
    * 数据/WebUI 文件的相对路径、大小与 sha256（**不含文件内容**）。

    也就是说：数据备份由备份流程另行负责，恢复点用于**核对与撤销**
    （接入托管模式前留档；验收失败时据其回滚到 2.x 布局）。

    导出本身**不复制任何数据文件**，只写 ``out_dir`` 下的一个 JSON（原子替换），
    并回填 ``inventory.restore_point_path``。并发安全同模块约定：全程只读源数据。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = time.time() if inventory.generated_at is None else float(inventory.generated_at)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(generated))
    ms = int((generated - int(generated)) * 1000)
    path = out_dir / f"restore_point_{ts}_{ms:03d}.json"
    suffix = 1
    while path.exists():
        path = out_dir / f"restore_point_{ts}_{ms:03d}_{suffix}.json"
        suffix += 1
    payload: Dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "generated_at": inventory.generated_at,
        "purpose": "2.x → 3.0 托管模式迁移恢复点（§6.4 从 2.x 迁移）：核对与撤销用清单快照",
        "sanitization": "仅含键名与计数、文件哈希与大小；不含 KV 值、凭据明文、文件内容",
        "plugins": [asdict(entry) for entry in inventory.plugins],
        "errors": list(inventory.errors),
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, path)
    inventory.restore_point_path = str(path)
    logger.info("restore_point_exported path=%s plugins=%d", path, len(inventory.plugins),
                extra={"event": "restore_point_exported"})
    return path
