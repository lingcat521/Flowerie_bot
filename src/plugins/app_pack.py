"""flowerie app pack —— 生成可离线导入的 ZIP（§6.5 三条命令之一）。

产物布局（包内一律相对路径，无绝对路径）：

    flowerie.app.json                     应用清单（根）
    manifest.checksums.json               全文件 SHA-256 清单（根）
    components/<组件>/...                 runtime=python/json 的组件（全平台一份）
    platforms/node/components/<组件>/...   runtime=node 的组件产物
    platforms/<平台>[-<架构>]/components/<组件>/...   runtime=exec 的组件（按 manifest 声明）

打包流程：
1. 先跑一次 `check_app`：fatal / error 级问题**拒绝打包**（issues 则拒绝，fatal 才拒绝
   的激进版——error 级问题会让包缺组件或契约破裂，带到导入端只会变成更难定位的安装失败）；
   warning 级问题（如未声明的孤儿组件目录）不阻断，只在报告里列出。
2. 按上面的布局收集文件；每个 ZIP 成员名经 `PluginInstaller._norm_name` 归一化并过
   `_check_member`（复用安装器的解包校验：路径穿越 / 绝对路径 / 反斜杠 / 深度上限，
   保证产物能被安装器原样接受），exec 入口保留可执行位。
3. 计算每个文件的 SHA-256 写入包内 `manifest.checksums.json`（导入端可复验）。
4. 文件数 / 解压后总大小沿用安装器上限（zip bomb 防护对称生效）。

退出码语义：0=打包成功；1=打包成功但带 warning；2=拒绝（check 未过 / IO 失败）。
"""
import hashlib
import json
import os
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.plugins.app_check import EXIT_FATAL, EXIT_ISSUES, EXIT_PASS, SEV_ERROR, SEV_FATAL, SEV_WARNING, check_app
from src.plugins.installer import DEFAULT_MAX_FILES, DEFAULT_MAX_UNZIPPED_BYTES, PluginInstaller
from src.plugins.manifest import PluginManifest, PluginManifestError

CHECKSUMS_NAME = "manifest.checksums.json"
CHECKSUMS_FORMAT = 1
#: 仅复制这些扩展名/约定的组件文件？不限制：组件目录整体复制（作者自负其内容），
#: 但符号链接与目录外的路径在写入时拒绝（与安装器一致）。

_EXEC_PLATFORMS = ("linux", "windows", "darwin", "android")
_EXEC_ARCHS = ("x64", "arm64", "x86")


# ===================== 数据类（可序列化） =====================

@dataclass
class PackReport:
    """pack_app 的可序列化报告。exit_code：0=成功 1=成功带 warning 2=拒绝。"""

    app_dir: str = ""
    app_id: str = ""
    ok: bool = False
    zip_path: str = ""
    files: List[str] = field(default_factory=list)
    file_count: int = 0
    total_bytes: int = 0
    checksums: Dict[str, str] = field(default_factory=dict)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    refused: List[Dict[str, Any]] = field(default_factory=list)
    check: Dict[str, Any] = field(default_factory=dict)
    exit_code: int = EXIT_FATAL

    def to_dict(self) -> Dict[str, Any]:
        return {"app_dir": self.app_dir, "app_id": self.app_id, "ok": self.ok,
                "zip_path": self.zip_path, "files": list(self.files),
                "file_count": self.file_count, "total_bytes": self.total_bytes,
                "checksums": dict(self.checksums),
                "warnings": list(self.warnings), "refused": list(self.refused),
                "check": self.check, "exit_code": self.exit_code}


# ===================== 布局计算 =====================

def component_platform_dir(manifest: PluginManifest) -> str:
    """组件产物在包内的目录前缀（§6.5「各平台随包附带的组件产物」）。"""
    if manifest.runtime in ("python", "json"):
        return "components/%s" % manifest.id
    if manifest.runtime == "node":
        return "platforms/node/components/%s" % manifest.id
    # exec：按 manifest 声明的平台/架构（any → platforms/any）
    parts = [manifest.platform or "any"]
    arch = manifest.arch or "any"
    if arch != "any":
        parts.append(arch)
    return "platforms/%s/components/%s" % ("-".join(parts), manifest.id)


def _walk_component(app_dir: str, component: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """收集组件目录下的普通文件。返回 ([(abs_path, rel_path)], [skip_reasons])。"""
    root = os.path.join(app_dir, "components", component)
    files: List[Tuple[str, str]] = []
    skips: List[str] = []
    if not os.path.isdir(root):
        return files, skips
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "__pycache__")
        for fname in sorted(filenames):
            if fname.endswith(".pyc") or fname.endswith(".pyo"):
                continue
            abspath = os.path.join(dirpath, fname)
            relpath = os.path.relpath(abspath, root)
            if os.path.islink(abspath):
                skips.append("跳过符号链接: %s" % relpath)
                continue
            if not os.path.isfile(abspath):
                continue
            files.append((abspath, relpath.replace(os.sep, "/")))
    return files, skips


def _load_component_manifest(app_dir: str, component: str) -> Optional[PluginManifest]:
    try:
        return PluginManifest.load(os.path.join(app_dir, "components", component, "manifest.json"))
    except (PluginManifestError, OSError):
        return None


# ===================== 主入口 =====================

def pack_app(app_dir: str, out_zip: Optional[str] = None) -> PackReport:
    """打包一个应用目录；成功返回带文件清单与 SHA-256 的 PackReport。"""
    app_dir = os.path.abspath(app_dir)
    report = PackReport(app_dir=app_dir)

    # 1) 打包前检查：fatal/error 拒绝，warning 列出
    check = check_app(app_dir)
    report.check = check.to_dict()
    report.app_id = check.app_id
    blocking = [i for i in check.issues if i.severity in (SEV_FATAL, SEV_ERROR)]
    if blocking:
        report.refused = [i.to_dict() for i in blocking]
        report.warnings = [i.to_dict() for i in check.issues if i.severity == SEV_WARNING]
        report.exit_code = EXIT_FATAL
        return report
    report.warnings = [i.to_dict() for i in check.issues if i.severity == SEV_WARNING]

    spec_path = os.path.join(app_dir, "flowerie.app.json")
    with open(spec_path, "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    components = spec.get("components") or {}

    # 2) 收集产物文件：(arcname, abspath, executable)
    entries: List[Tuple[str, str, bool]] = [("flowerie.app.json", spec_path, False)]
    total_unzipped = 0
    for component in sorted(components.keys()):
        manifest = _load_component_manifest(app_dir, component)
        if manifest is None:
            # check 已保证组件存在且 manifest 合法；此处兜底（不越过 check 结论）
            report.refused.append({"kind": "bad_manifest", "severity": SEV_ERROR,
                                   "component": component, "message": "组件 manifest 不可加载"})
            report.exit_code = EXIT_FATAL
            return report
        base = component_platform_dir(manifest)
        files, skips = _walk_component(app_dir, component)
        for skip in skips:
            report.warnings.append({"kind": "pack", "severity": SEV_WARNING,
                                    "component": component, "message": skip})
        for abspath, relpath in files:
            arcname = "%s/%s" % (base, relpath)
            executable = manifest.runtime == "exec" and relpath == manifest.entry
            entries.append((arcname, abspath, executable))
            total_unzipped += os.path.getsize(abspath)
    if len(entries) > DEFAULT_MAX_FILES:
        report.refused.append({"kind": "pack", "severity": SEV_ERROR, "component": "-",
                               "message": "文件数超过上限（%d > %d）" % (len(entries), DEFAULT_MAX_FILES)})
        report.exit_code = EXIT_FATAL
        return report
    if total_unzipped > DEFAULT_MAX_UNZIPPED_BYTES:
        report.refused.append({"kind": "pack", "severity": SEV_ERROR, "component": "-",
                               "message": "解压后总大小超过上限（%d > %d 字节）"
                                          % (total_unzipped, DEFAULT_MAX_UNZIPPED_BYTES)})
        report.exit_code = EXIT_FATAL
        return report

    # 3) 写 ZIP：边写边算 SHA-256，最后把校验和清单写进包内
    if out_zip is None:
        out_zip = os.path.join(os.getcwd(), "%s.zip" % (check.app_id or "app"))
    out_zip = os.path.abspath(out_zip)
    installer = PluginInstaller(plugins_dir=app_dir)
    try:
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for arcname, abspath, executable in entries:
                info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
                _validate_member(installer, info)
                with open(abspath, "rb") as fh:
                    data = fh.read()
                info.external_attr = (0o755 if executable else 0o644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)
                report.files.append(arcname)
                report.total_bytes += len(data)
                report.checksums[arcname] = _sha256_bytes(data)
            zf.writestr(CHECKSUMS_NAME,
                        json.dumps({"format": CHECKSUMS_FORMAT, "app": check.app_id,
                                    "files": report.checksums}, ensure_ascii=False,
                                   sort_keys=True, indent=2))
            report.files.append(CHECKSUMS_NAME)
    except OSError as e:
        report.refused.append({"kind": "pack", "severity": SEV_FATAL, "component": "-",
                               "message": "写 ZIP 失败: %s: %s" % (type(e).__name__, e)})
        report.exit_code = EXIT_FATAL
        return report

    report.ok = True
    report.zip_path = out_zip
    report.file_count = len(report.files)
    report.exit_code = EXIT_ISSUES if report.warnings else EXIT_PASS
    return report


def _validate_member(installer: PluginInstaller, info: zipfile.ZipInfo) -> None:
    """复用 PluginInstaller 的解包校验检查成员名（安装器会按同一规则验收本包）。"""
    installer._check_member(info)  # noqa: SLF001 - 同包复用解包校验，不重写规则


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
