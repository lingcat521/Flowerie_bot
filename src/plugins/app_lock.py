"""`flowerie.lock.json` 锁文件（§6.3 表格「宿主解析后生成，可导出」+「确定性」+「绑定和调用」）。

§6.3 对锁文件的要求与本模块的映射：

- 「宿主解析后生成，可导出」——宿主在解析成功后调用 ``build_lock`` 生成锁文件，
  ``write_lock`` 以规范 JSON（排序键、ensure_ascii=False、缩进 2）落盘，``read_lock`` 读回
  并校验 ``format=1`` 与摘要/版本自洽。锁文件**只**记录「确定选中了哪个实现、版本、
  平台产物及其 SHA-256，并记录契约摘要」。
- 「另一台同平台机器可用相同产物离线复现」——``verify_lock_offline(lock, app_dir)`` 只凭
  「应用目录里的组件文件 + 锁文件」完成验证：**不需要**联网、不需要 apps.db / 部署库。
  哈希只对组件内**相对路径**计算，因此导出到不同绝对路径的同平台机器结果一致。
- 「群号、操作员授权和业务数据保存在本机」——锁文件结构天然不含任何会话/授权/业务数据；
  ``host`` 摘要只有 Python 版本与 ``sys.platform``，不含主机名/IP/用户名等隐私。
- 「确定性·首版要求组件版本精确、服务主版本和契约摘要一致」——
  1) 组件版本精确：``LockedComponent.version`` 与磁盘 ``manifest.json`` 的版本逐字节比对；
  2) 服务主版本一致：契约摘要重算比对（``contract_digest`` 覆盖 provides/requires 的
     service 与 major，主版本变化必然改变摘要）；
  3) 契约摘要一致：每个组件的 ``services.json`` 经 ``app_spec.parse_services_descriptor``
     解析后由 ``app_spec.contract_digest`` 重算，与锁定值比对。

组件目录哈希（聚合算法）：对组件目录下**所有文件**（递归；过滤 ``__pycache__`` 目录、
``.pyc``/``.pyo`` 后缀与符号链接）逐文件算 sha256，再对「相对路径:sha256」**排序**后的
列表整体计算 sha256——结果确定，且与文件遍历顺序无关。

边界（后续装配层负责）：本模块**只**生成/落盘/校验锁文件，不做权限核对（§6.3「权限和归属」）、
不做平台产物内容校验（``platform_artifacts`` 只原样记录清单 extras 中的声明）、
不做升级差异（§6.4）；绑定解析由 ``app_spec.resolve_bindings`` 完成，本模块只消费其结果。

安全：非法输入一律抛出结构化 ``LockError``（ValueError 子类，消息含字段定位与原因），
永不吞异常。``verify_lock``/``verify_lock_offline`` 返回 ``VerifyResult``，把失败定位到
「组件 + 字段（sha256 / contract_digest / version / files）」，供安装页直接展示。

证据等级：[CODE] 由 tests/test_app_lock.py 覆盖（临时目录 + 仓库 tests/app_fixtures 样例）。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.plugins.app_spec import (
    AppManifest,
    ResolveResult,
    contract_digest,
    parse_services_descriptor,
)

LOCK_FORMAT = 1  # flowerie.lock.json 的唯一受支持 format
LOCK_NAME = "flowerie.lock.json"
MANIFEST_NAME = "manifest.json"  # 组件的 v1 插件清单（版本精确性比对的数据源）
SERVICES_NAME = "services.json"  # 组件的可选服务契约（契约摘要的数据源）
_SKIP_DIRS = frozenset({"__pycache__"})  # 聚合哈希时跳过的目录名
_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})  # 聚合哈希时跳过的字节码后缀
_LOCK_KEYS = frozenset(  # 锁文件的全部顶层键（LockFile.from_dict 拒绝未知顶层键）
    "format app_id app_version deployment_id revision generated_at components bindings host".split()
)
_BINDING_STR_KEYS = "alias service provider_component provider_version consumer_component consumer_version".split()
_CHUNK = 64 * 1024


class LockError(ValueError):
    """锁文件生成 / 落盘 / 读回的非法输入：携带字段定位与原因，可直接给安装页展示。

    - ``field``：出错字段路径，如 ``component_files`` / ``format``；
    - ``reason``：人话原因。
    """

    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


@dataclass(frozen=True)
class LockedComponent:
    """锁定的组件（§6.3：确定选中了哪个实现、版本、平台产物及其 SHA-256）。

    - ``component_id`` / ``version``：组件 id 与**精确版本**（来自应用清单 components）；
    - ``sha256``：组件目录全部文件（过滤字节码/缓存/符号链接后）的聚合哈希；
    - ``platform_artifacts``：应用清单 extras 中本组件在各平台的产物声明（原样透传）；
    - ``contract_digest``：本组件 ``services.json`` 的契约摘要（``app_spec.contract_digest``）。
    """

    component_id: str
    version: str
    sha256: str
    platform_artifacts: dict[str, Any] = field(default_factory=dict)
    contract_digest: str = ""


@dataclass(frozen=True)
class LockedBinding:
    """锁定的接口绑定（§6.3「绑定和调用」：解析结果固化，消息处理只查锁定的绑定）。

    消费方组件以 ``alias`` 调用提供方组件的 ``service@major``；版本取自应用清单
    （``ResolvedBinding`` 的 consumer_version / provider_version），保证「组件版本精确」。
    """

    alias: str
    service: str
    major: int
    provider_component: str
    provider_version: str
    consumer_component: str
    consumer_version: str


@dataclass(frozen=True)
class LockFile:
    """`flowerie.lock.json` 的内存表达（§6.3 表格）。

    - ``format``：锁文件格式版本，当前仅 1；
    - ``app_id`` / ``app_version``：应用 id 与版本（来自 `flowerie.app.json`）；
    - ``deployment_id`` / ``revision``：所属部署与修订号（§6.4「整组激活」的活动修订）；
    - ``generated_at``：生成时刻（UTC，ISO 8601，``Z`` 结尾）；
    - ``components`` / ``bindings``：锁定组件与绑定（均按声明顺序，frozen tuple）；
    - ``host``：生成机器摘要（``host_summary()``）——只有 Python 版本与 ``sys.platform``，
      **不含**主机名/IP/用户名等隐私；群号、操作员授权和业务数据从不进入锁文件。
    """

    format: int
    app_id: str
    app_version: str
    deployment_id: str
    revision: int
    generated_at: str
    components: tuple[LockedComponent, ...]
    bindings: tuple[LockedBinding, ...]
    host: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为规范 dict（写盘前；``write_lock`` 再做排序键/缩进序列化）。"""
        return {
            "format": self.format,
            "app_id": self.app_id,
            "app_version": self.app_version,
            "deployment_id": self.deployment_id,
            "revision": self.revision,
            "generated_at": self.generated_at,
            "components": [
                {
                    "component_id": c.component_id,
                    "version": c.version,
                    "sha256": c.sha256,
                    "platform_artifacts": dict(c.platform_artifacts),
                    "contract_digest": c.contract_digest,
                }
                for c in self.components
            ],
            "bindings": [
                {
                    "alias": b.alias,
                    "service": b.service,
                    "major": b.major,
                    "provider_component": b.provider_component,
                    "provider_version": b.provider_version,
                    "consumer_component": b.consumer_component,
                    "consumer_version": b.consumer_version,
                }
                for b in self.bindings
            ],
            "host": dict(self.host),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LockFile:
        """从 dict 重建 LockFile 并校验「format=1 + 摘要/版本自洽」（供 ``read_lock``）。

        校验：必填字段齐备；format==1；revision 为 ≥1 整数；组件 sha256/contract_digest
        为 64 位十六进制；version 为 x.y.z；组件 id 唯一；绑定的 provider/consumer
        组件都在 components 内；无未知顶层键（锁文件是宿主生成的确定性产物）。
        非法输入抛 ``LockError``（含字段定位），永不吞异常。
        """
        if not isinstance(data, dict):
            raise LockError("$", f"锁文件必须是 JSON 对象（实际类型: {type(data).__name__}）")
        unknown = sorted(set(data) - _LOCK_KEYS)
        if unknown:
            raise LockError("$", f"锁文件含未知顶层键: {unknown}")
        fmt = data.get("format")
        if isinstance(fmt, bool) or not isinstance(fmt, int):
            raise LockError("format", f"format 必须是整数（实际值: {fmt!r}）")
        if fmt != LOCK_FORMAT:
            raise LockError("format", f"仅支持 format={LOCK_FORMAT}（实际值: {fmt!r}）")
        app_id = _expect_str(data.get("app_id"), "app_id")
        app_version = _expect_version(data.get("app_version"), "app_version")
        deployment_id = _expect_str(data.get("deployment_id"), "deployment_id")
        revision = data.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise LockError("revision", f"revision 必须是 ≥1 的整数（实际值: {revision!r}）")
        generated_at = _expect_str(data.get("generated_at"), "generated_at")
        host = data.get("host", {})
        if not isinstance(host, dict):
            raise LockError("host", f"host 必须是 JSON 对象（实际类型: {type(host).__name__}）")

        raw_components = data.get("components")
        if not isinstance(raw_components, list) or not raw_components:
            raise LockError("components", "components 必须是非空数组")
        seen: set[str] = set()
        components: list[LockedComponent] = []
        for idx, raw in enumerate(raw_components):
            path = f"components[{idx}]"
            if not isinstance(raw, dict):
                raise LockError(path, f"必须是 JSON 对象（实际类型: {type(raw).__name__}）")
            cid = _expect_str(raw.get("component_id"), f"{path}.component_id")
            if cid in seen:
                raise LockError(f"{path}.component_id", f"组件 {cid!r} 重复出现")
            seen.add(cid)
            version = _expect_version(raw.get("version"), f"{path}.version")
            sha = raw.get("sha256")
            if not _is_hex_digest(sha):
                raise LockError(f"{path}.sha256", f"sha256 必须是 64 位十六进制（实际值: {sha!r}）")
            digest = raw.get("contract_digest", "")
            if not _is_hex_digest(digest):
                raise LockError(
                    f"{path}.contract_digest", f"contract_digest 必须是 64 位十六进制（实际值: {digest!r}）"
                )
            arts = raw.get("platform_artifacts", {})
            if not isinstance(arts, dict):
                raise LockError(
                    f"{path}.platform_artifacts",
                    f"platform_artifacts 必须是 JSON 对象（实际类型: {type(arts).__name__}）",
                )
            components.append(
                LockedComponent(
                    component_id=cid, version=version, sha256=sha, platform_artifacts=dict(arts), contract_digest=digest
                )
            )

        raw_bindings = data.get("bindings", [])
        if not isinstance(raw_bindings, list):
            raise LockError("bindings", "bindings 必须是数组")
        bindings: list[LockedBinding] = []
        for idx, raw in enumerate(raw_bindings):
            path = f"bindings[{idx}]"
            if not isinstance(raw, dict):
                raise LockError(path, f"必须是 JSON 对象（实际类型: {type(raw).__name__}）")
            fields = {key: _expect_str(raw.get(key), f"{path}.{key}") for key in _BINDING_STR_KEYS}
            major = raw.get("major")
            if isinstance(major, bool) or not isinstance(major, int) or major < 1:
                raise LockError(f"{path}.major", f"major 必须是 ≥1 的整数（实际值: {major!r}）")
            for role in ("provider_component", "consumer_component"):
                if fields[role] not in seen:
                    raise LockError(f"{path}.{role}", f"{role} {fields[role]!r} 不在 components 内")
            bindings.append(LockedBinding(major=major, **fields))
        return cls(
            format=fmt,
            app_id=app_id,
            app_version=app_version,
            deployment_id=deployment_id,
            revision=revision,
            generated_at=generated_at,
            components=tuple(components),
            bindings=tuple(bindings),
            host=dict(host),
        )


@dataclass(frozen=True)
class VerifyFailure:
    """验证失败项：定位到「组件 + 字段」，供安装页/CLI 直接展示（§6.3「确定性」冲突链）。

    - ``component_id``：涉及的组件 id（应用级检查为空串）；
    - ``field``：``sha256`` | ``contract_digest`` | ``version`` | ``files`` | ``app_id`` | ``app_version``；
    - ``expected`` / ``actual``：期望值与实际值（人可读）；
    - ``detail``：补充说明（如哪个文件、缺失原因）。
    """

    component_id: str
    field: str
    expected: str
    actual: str
    detail: str = ""

    @property
    def message(self) -> str:
        where = f"组件 {self.component_id!r}" if self.component_id else "应用级"
        text = f"{where} 字段 {self.field!r} 校验失败: 期望 {self.expected!r}，实际 {self.actual!r}"
        return f"{text}（{self.detail}）" if self.detail else text


@dataclass(frozen=True)
class VerifyResult:
    """``verify_lock`` / ``verify_lock_offline`` 的结果。

    - ``ok``：所有组件的 sha256 / 契约摘要 / 版本精确性全部一致；
    - ``failures``：失败项（按组件声明顺序，含具体组件与字段）。
    """

    ok: bool
    failures: tuple[VerifyFailure, ...] = ()

    @property
    def messages(self) -> list[str]:
        return [f.message for f in self.failures]


def host_summary() -> dict[str, Any]:
    """生成机器摘要（§6.3：可导出，但不含隐私）。

    只含 Python 版本与 ``sys.platform``（同平台机器的判定依据）；刻意**不**包含
    主机名、IP、用户名、``getpass`` 等任何可定位到物理机器或操作者的信息。
    """
    return {"python_version": platform.python_version(), "platform": sys.platform}


def _expect_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise LockError(path, f"必须是非空字符串（实际值: {value!r}）")
    return value


def _is_hex_digest(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _is_version(value: Any) -> bool:
    """x.y.z 校验（刻意不用正则，避免引入任何回溯形状）。"""
    if not isinstance(value, str):
        return False
    parts = value.split(".")
    if len(parts) != 3:
        return False
    return all(part.isascii() and part.isdigit() for part in parts)


def _expect_version(value: Any, path: str) -> str:
    if not _is_version(value):
        raise LockError(path, f"版本必须是 x.y.z 格式（实际值: {value!r}）")
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _skipped(rel: str) -> bool:
    """相对路径是否应被过滤：字节码后缀，或路径任一段为缓存目录（如 ``__pycache__/x.py``）。"""
    path = Path(rel)
    if path.suffix in _SKIP_SUFFIXES:
        return True
    return any(part in _SKIP_DIRS for part in path.parts)


def collect_component_files(root: Path) -> list[Path]:
    """递归收集组件目录下的**所有文件**（过滤 ``__pycache__`` / ``.pyc`` / ``.pyo`` / 符号链接）。

    返回排序后的路径列表；目录与文件均不跟随符号链接（``followlinks=False``，
    且显式剔除符号链接目录与文件，防止链接引入目录外内容）。
    """
    root = Path(root)
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or Path(name).suffix in _SKIP_SUFFIXES:
                continue
            found.append(path)
    return found


def _component_root(files: list[Path]) -> Path:
    """文件列表的公共父目录（组件内相对路径的基准，跨机导出时只看相对路径）。"""
    try:
        return Path(os.path.commonpath([str(p.parent) for p in files]))
    except ValueError as exc:
        raise LockError("component_files", f"文件列表无法定位公共父目录（混用绝对/相对路径或跨盘符?）: {exc}") from exc


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError as exc:
        raise LockError("component_files", f"文件 {path!s} 不在公共父目录 {root!s} 之下") from exc


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def component_sha256(files: list[Path], root: Path | None = None) -> str:
    """组件目录聚合哈希：逐文件 sha256 后，对「相对路径:sha256」**排序列表**再算 sha256。

    - 排序保证结果确定且**与文件遍历顺序无关**（不同机器、不同 os.walk 顺序结果相同）；
    - 输入列表中的 ``__pycache__`` / ``.pyc`` / ``.pyo`` / 符号链接会被过滤；
    - ``root`` 缺省时取文件列表的公共父目录；相对路径以 POSIX 分隔符表示（跨平台一致）。
    """
    if not files:
        raise LockError("component_files", "文件列表为空，无法计算聚合哈希")
    base = root if root is not None else _component_root(files)
    entries: list[str] = []
    for path in files:
        rel = _relative(Path(path), Path(base))
        if _skipped(rel) or Path(path).is_symlink():
            continue
        entries.append(f"{rel}:{_file_sha256(Path(path))}")
    if not entries:
        raise LockError("component_files", "过滤缓存/字节码/符号链接后没有可哈希的文件")
    payload = "\n".join(sorted(entries)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _services_descriptor_for(files: list[Path], root: Path):
    """从组件文件列表中找 ``services.json`` 并解析；缺失时返回空描述符（摘要确定）。"""
    services = next((p for p in files if _relative(Path(p), root) == SERVICES_NAME), None)
    if services is None:
        return parse_services_descriptor({})
    try:
        data = json.loads(Path(services).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LockError("component_files", f"services.json 解析失败（{services!s}）: {exc}") from exc
    if not isinstance(data, dict):
        raise LockError("component_files", f"services.json 必须是 JSON 对象（{services!s}）")
    return parse_services_descriptor(data)


def _manifest_version_for(files: list[Path], root: Path) -> str | None:
    """从组件文件列表中读 ``manifest.json`` 的 version；缺失/不可读时返回 None。"""
    manifest = next((p for p in files if _relative(Path(p), root) == MANIFEST_NAME), None)
    if manifest is None:
        return None
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    return version if isinstance(version, str) else None


def _platform_artifacts_for(manifest_extras: dict[str, Any], component_id: str) -> dict[str, Any]:
    """从应用清单 extras 提取本组件的平台产物声明（§6.3：各平台随包附带的组件产物）。

    extras 形如 ``{"platform_artifacts": {"linux_x64": {"editor_py": "dist/editor_py.zip"}}}``；
    未声明本组件的平台不出现在本组件的 ``platform_artifacts`` 里。
    """
    raw = manifest_extras.get("platform_artifacts")
    if not isinstance(raw, dict):
        return {}
    arts: dict[str, Any] = {}
    for plat, mapping in raw.items():
        if isinstance(mapping, dict) and component_id in mapping:
            arts[str(plat)] = mapping[component_id]
    return arts


def build_lock(
    manifest: AppManifest,
    resolved: ResolveResult,
    component_files: dict[str, list[Path]],
    *,
    deployment_id: str,
    revision: int,
) -> LockFile:
    """生成锁文件（§6.3：宿主解析后生成——**解析完成后**固化解锁结果）。

    - ``manifest``：`flowerie.app.json` 解析结果（组件精确版本与平台产物声明来源）；
    - ``resolved``：``app_spec.resolve_bindings`` 的**成功**结果（存在冲突时拒绝生成锁文件）；
    - ``component_files``：组件 id → 该组件目录下**所有文件**（含 manifest/services；
      缓存/字节码/符号链接会被过滤，见 ``component_sha256``）；
    - ``deployment_id`` / ``revision``：所属部署与修订号（§6.4「整组激活」的活动修订）。

    返回的 LockFile 记录：每个组件的精确版本、聚合 sha256、平台产物声明与契约摘要
    （``app_spec.contract_digest``），以及解析成功的绑定（含消费/提供方版本）。
    非法输入抛 ``LockError``（含字段定位），永不吞异常。
    """
    if not isinstance(manifest, AppManifest):
        raise LockError("manifest", f"manifest 需要 AppManifest（实际类型: {type(manifest).__name__}）")
    if not isinstance(resolved, ResolveResult):
        raise LockError("resolved", f"resolved 需要 ResolveResult（实际类型: {type(resolved).__name__}）")
    if not resolved.ok:
        kinds = sorted({e.kind for e in resolved.errors})
        raise LockError("resolved", f"存在未解决的冲突（{kinds}），锁文件必须在解析成功后生成")
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        raise LockError("deployment_id", f"deployment_id 必须是非空字符串（实际值: {deployment_id!r}）")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise LockError("revision", f"revision 必须是 ≥1 的整数（实际值: {revision!r}）")
    if not isinstance(component_files, dict):
        raise LockError("component_files", f"component_files 必须是 dict（实际类型: {type(component_files).__name__}）")

    missing = sorted(cid for cid in manifest.components if not component_files.get(cid))
    if missing:
        raise LockError(
            "component_files", f"组件 {missing} 的文件列表缺失或为空（必需包含 manifest/services 等全部文件）"
        )

    components: list[LockedComponent] = []
    for cid in sorted(manifest.components):
        files = [Path(p) for p in component_files[cid]]
        root = _component_root(files)
        components.append(
            LockedComponent(
                component_id=cid,
                version=manifest.components[cid],
                sha256=component_sha256(files, root=root),
                platform_artifacts=_platform_artifacts_for(manifest.extras, cid),
                contract_digest=contract_digest(_services_descriptor_for(files, root)),
            )
        )

    bindings = tuple(
        LockedBinding(
            alias=b.alias,
            service=b.service,
            major=b.major,
            provider_component=b.provider,
            provider_version=b.provider_version,
            consumer_component=b.consumer,
            consumer_version=b.consumer_version,
        )
        for b in resolved.bindings
    )

    return LockFile(
        format=LOCK_FORMAT,
        app_id=manifest.id,
        app_version=manifest.version,
        deployment_id=deployment_id.strip(),
        revision=revision,
        generated_at=_now_iso(),
        components=tuple(components),
        bindings=bindings,
        host=host_summary(),
    )


def write_lock(lock: LockFile, dest: Path) -> Path:
    """把锁文件以规范 JSON 落盘（排序键、``ensure_ascii=False``、缩进 2，末尾换行）。

    规范化序列化保证：同样的 LockFile 在任何机器上写出字节级一致的文件（``generated_at``
    除外——它记录生成时刻），便于导出包用摘要复验。返回落盘路径。
    """
    if not isinstance(lock, LockFile):
        raise LockError("lock", f"lock 需要 LockFile（实际类型: {type(lock).__name__}）")
    dest = Path(dest)
    if dest.is_dir():
        raise LockError("lock", f"目标路径已存在且是目录: {dest!s}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(lock.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
    dest.write_text(payload + "\n", encoding="utf-8")
    return dest


def read_lock(path: Path) -> LockFile:
    """读回锁文件并校验 ``format=1`` 与摘要/版本自洽（``LockFile.from_dict`` 规则）。

    校验失败抛 ``LockError``（含字段定位）；磁盘读取/JSON 解析失败同样转成 ``LockError``。
    """
    path = Path(path)
    try:
        payload = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LockError("$", f"锁文件读取失败（{path!s}）: {exc}") from exc
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise LockError("$", f"锁文件不是合法 JSON（{path!s}）: {exc}") from exc
    return LockFile.from_dict(data)


def _verify_component(comp: LockedComponent, files: list[Path], root: Path) -> list[VerifyFailure]:
    """单个组件的三项核对：聚合 sha256 / 契约摘要 / 版本精确性（§6.3「确定性」首版三要求）。"""
    failures: list[VerifyFailure] = []

    def add(field: str, expected: str, actual: str, detail: str) -> None:
        failures.append(
            VerifyFailure(component_id=comp.component_id, field=field, expected=expected, actual=actual, detail=detail)
        )

    files = [Path(p) for p in files]
    actual_sha = component_sha256(files, root=root)
    if actual_sha != comp.sha256:
        add("sha256", comp.sha256, actual_sha, "组件目录文件内容与锁定值不一致（逐文件聚合后比对）")
    actual_digest = contract_digest(_services_descriptor_for(files, root))
    if actual_digest != comp.contract_digest:
        add(
            "contract_digest",
            comp.contract_digest,
            actual_digest,
            f"组件 {SERVICES_NAME} 的契约摘要与锁定值不一致（含服务主版本）",
        )
    actual_version = _manifest_version_for(files, root)
    if actual_version != comp.version:
        add(
            "version",
            comp.version,
            actual_version if actual_version is not None else "<缺失>",
            f"组件 {MANIFEST_NAME} 的版本与锁定值不一致（首版要求组件版本精确）",
        )
    return failures


def verify_lock(lock: LockFile, component_files: dict[str, list[Path]]) -> VerifyResult:
    """验证锁文件与「本机组件文件」一致（安装/升级后、导出前的自检）。

    逐个组件重算：聚合 sha256、契约摘要（``contract_digest``，覆盖服务主版本）、
    版本精确性（磁盘 ``manifest.json`` 的版本）。失败时按组件声明顺序列出
    「组件 + 字段」级的失败项（供安装页直接展示冲突链）。
    """
    if not isinstance(lock, LockFile):
        raise LockError("lock", f"lock 需要 LockFile（实际类型: {type(lock).__name__}）")
    if not isinstance(component_files, dict):
        raise LockError("component_files", f"component_files 必须是 dict（实际类型: {type(component_files).__name__}）")
    failures: list[VerifyFailure] = []
    for comp in lock.components:
        files = component_files.get(comp.component_id)
        if not files:
            failures.append(
                VerifyFailure(
                    component_id=comp.component_id,
                    field="files",
                    expected="≥1 个文件",
                    actual="0",
                    detail="锁文件引用的组件在 component_files 中缺失或为空",
                )
            )
            continue
        root = _component_root([Path(p) for p in files])
        failures.extend(_verify_component(comp, files, root))
    return VerifyResult(ok=not failures, failures=tuple(failures))


def verify_lock_offline(lock: LockFile, app_dir: Path) -> VerifyResult:
    """离线复现验证（§6.3：另一台同平台机器可用相同产物离线复现）。

    只凭「``app_dir`` 里的组件文件 + 锁文件」验证：组件文件按约定布局
    ``app_dir/components/<组件>/`` 递归收集（过滤缓存/字节码/符号链接），
    ``flowerie.app.json``（存在时）用于应用级 id/版本比对。**不需要**联网、
    不需要 apps.db / 部署库；群号、操作员授权和业务数据不在锁文件内，本验证也不涉及。
    """
    if not isinstance(lock, LockFile):
        raise LockError("lock", f"lock 需要 LockFile（实际类型: {type(lock).__name__}）")
    app_dir = Path(app_dir)
    failures: list[VerifyFailure] = []
    app_manifest = app_dir / "flowerie.app.json"
    if app_manifest.is_file():
        try:
            data = json.loads(app_manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LockError("$", f"应用清单解析失败（{app_manifest!s}）: {exc}") from exc
        if not isinstance(data, dict):
            raise LockError("$", f"应用清单必须是 JSON 对象（{app_manifest!s}）")
        detail = "应用目录的 flowerie.app.json 与锁文件不一致"
        if data.get("id") != lock.app_id:
            failures.append(
                VerifyFailure(
                    component_id="", field="app_id", expected=lock.app_id, actual=str(data.get("id")), detail=detail
                )
            )
        if data.get("version") != lock.app_version:
            failures.append(
                VerifyFailure(
                    component_id="",
                    field="app_version",
                    expected=lock.app_version,
                    actual=str(data.get("version")),
                    detail=detail,
                )
            )

    for comp in lock.components:
        cdir = app_dir / "components" / comp.component_id
        if not cdir.is_dir():
            failures.append(
                VerifyFailure(
                    component_id=comp.component_id,
                    field="files",
                    expected=f"目录 {cdir!s}",
                    actual="<缺失>",
                    detail="应用目录中不存在该组件的目录（离线包不完整）",
                )
            )
            continue
        files = collect_component_files(cdir)
        if not files:
            failures.append(
                VerifyFailure(
                    component_id=comp.component_id,
                    field="files",
                    expected="≥1 个文件",
                    actual="0",
                    detail=f"组件目录 {cdir!s} 过滤缓存/字节码/符号链接后为空",
                )
            )
            continue
        failures.extend(_verify_component(comp, files, cdir))
    return VerifyResult(ok=not failures, failures=tuple(failures))
