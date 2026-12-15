"""PluginManifest：插件统一契约（manifest.json 严格校验）。

字段（全部必须经过 schema 校验，未知字段一律拒绝 —— 防 manifest 注入）：
- id           小写字母开头，[a-z0-9_-]，≤32 字符
- name         1~64 字符
- version      x.y.z
- runtime      python | node | json | exec
- entry        相对路径文件名（禁止绝对路径 / .. / \\）
- platform     仅 runtime=exec：any | linux | windows | darwin | android（默认 any）
- arch         仅 runtime=exec：any | x64 | arm64 | x86（默认 any）
- api_version  仅支持 "1"
- permissions  允许的权限键列表（见 permissions.ALL_PERMISSIONS）
- author / description / config 可选
- declarations 仅 runtime=json 时允许（声明式插件规则）

安全：本模块只做**校验与数据表达**，不包含任何执行逻辑；
执行路径（Python/Node 子进程）与权限检查见 runtime.py / manager.py。
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from src.plugins.permissions import ALL_PERMISSIONS, is_call_permission
from src.plugins.webui_loader import PAGE_EXTS, PluginWebuiPathError, validate_relative


def regex_is_safe(pattern: str, *, max_length: int = 200) -> bool:
    """声明式规则正则安全闸门：拒绝嵌套量词等可灾难性回溯的模式。"""
    text = str(pattern or "")
    if not text or len(text) > max_length:
        return False
    try:
        try:
            from re import _constants as sre_constants
            from re import _parser as sre_parse
        except ImportError:
            import sre_constants
            import sre_parse
        tree = sre_parse.parse(text, 0)
        repeated = (sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT)
        if hasattr(sre_constants, "POSSESSIVE_REPEAT"):
            repeated = repeated + (sre_constants.POSSESSIVE_REPEAT,)

        assert_op = getattr(sre_constants, "ASSERT", None)
        assert_not_op = getattr(sre_constants, "ASSERT_NOT", None)
        atomic_op = getattr(sre_constants, "ATOMIC_GROUP", None)
        groupref_exists_op = getattr(sre_constants, "GROUPREF_EXISTS", None)

        def walk(seq, depth):
            for op, av in seq:
                if op in repeated:
                    if depth > 0:
                        return False
                    if isinstance(av, tuple) and len(av) == 3 and not walk(av[2], depth + 1):
                        return False
                elif op is sre_constants.SUBPATTERN:
                    if not walk(av[3], depth):
                        return False
                elif op is sre_constants.BRANCH:
                    for branch in av[1]:
                        if not walk(branch, depth):
                            return False
                elif op in (assert_op, assert_not_op):
                    # 前瞻/后顾同样是可回溯子表达式：必须递归检查内部的嵌套量词
                    if isinstance(av, tuple) and len(av) == 2 and not walk(av[1], depth):
                        return False
                elif op is atomic_op:
                    if not walk(av, depth):
                        return False
                elif op is groupref_exists_op:
                    # (group, yes-pattern, no-pattern)
                    if isinstance(av, tuple) and len(av) == 3:
                        if not walk(av[1], depth):
                            return False
                        if av[2] is not None and not walk(av[2], depth):
                            return False
            return True

        return walk(tree, 0)
    except Exception:  # noqa: BLE001 - 无法解析按不安全处理
        return False

# 允许的 manifest 顶层字段（严格白名单）
_ALLOWED_KEYS = frozenset({
    "id", "name", "version", "author", "description", "runtime",
    "entry", "api_version", "permissions", "config", "declarations", "web_ui",
    "platform", "arch",
})

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
# 条目路径：无前导 / 、无 .. 段、无反斜杠、每段 [A-Za-z0-9_.-]
_ENTRY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,127}$")
_RUNTIMES = ("python", "node", "json", "exec")
# exec runtime：entry 是可直接执行的文件（编译产物，或带 shebang 的可执行脚本），
# 插件自行实现 Plugin API v1 的 stdin/stdout JSON-Lines 协议，主进程不假设任何语言。
# platform/arch 用于同一插件的多平台分包：每包只声明自己能跑的宿主，不匹配则拒绝启用。
_PLATFORMS = ("any", "linux", "windows", "darwin", "android")
_ARCHS = ("any", "x64", "arm64", "x86")
_PLATFORM_ALIASES = {"linux2": "linux", "linux": "linux", "darwin": "darwin",
                     "win32": "windows", "cygwin": "windows", "msys": "windows"}
_ARCH_ALIASES = {"x86_64": "x64", "amd64": "x64", "x64": "x64",
                 "aarch64": "arm64", "arm64": "arm64",
                 "i386": "x86", "i686": "x86", "x86": "x86"}


def host_platform() -> str:
    """当前宿主平台（与 manifest.platform 同一命名空间）。"""
    import sys as _sys
    return _PLATFORM_ALIASES.get(_sys.platform, _sys.platform)


def host_arch() -> str:
    """当前宿主架构（与 manifest.arch 同一命名空间）。"""
    import platform as _platform
    machine = (_platform.machine() or "").lower()
    return _ARCH_ALIASES.get(machine, machine)
_API_VERSIONS = ("1",)
MAX_MANIFEST_BYTES = 64 * 1024          # manifest.json 大小上限（64KB）
MAX_PERMISSIONS = 24                    # 权限声明上限
MAX_NAME_LEN = 64
MAX_AUTHOR_LEN = 64
MAX_DESC_LEN = 500
MAX_CONFIG_CHARS = 16 * 1024            # config 对象序列化上限（16KB）
MAX_DECLARATIONS = 64                   # 声明式规则条数上限


class PluginManifestError(ValueError):
    """manifest 校验失败（携带可展示的拒绝原因）。"""


class PluginManifest:
    """校验通过的插件 manifest（不可变数据对象）。"""

    __slots__ = ("id", "name", "version", "author", "description", "runtime",
                 "entry", "api_version", "permissions", "config", "declarations",
                 "web_ui", "platform", "arch")

    def __init__(self, id: str, name: str, version: str, runtime: str, entry: str,
                 api_version: str, permissions: List[str], author: str = "",
                 description: str = "", config: Optional[Dict[str, Any]] = None,
                 declarations: Optional[List[Dict[str, Any]]] = None,
                 web_ui: Optional[Dict[str, Any]] = None,
                 platform: str = "any", arch: str = "any"):
        self.id = id
        self.name = name
        self.version = version
        self.author = author
        self.description = description
        self.runtime = runtime
        self.entry = entry
        self.api_version = api_version
        self.permissions = list(permissions)
        self.config = dict(config or {})
        self.declarations = list(declarations or [])
        self.web_ui = web_ui
        self.platform = platform
        self.arch = arch

    # ---------- 校验 ----------
    @classmethod
    def load(cls, manifest_path: str) -> "PluginManifest":
        """从磁盘读取并校验 manifest.json（大小上限）。"""
        import os
        if not os.path.isfile(manifest_path):
            raise PluginManifestError("manifest.json 不存在")
        if os.path.getsize(manifest_path) > MAX_MANIFEST_BYTES:
            raise PluginManifestError(f"manifest.json 超过大小上限（{MAX_MANIFEST_BYTES} 字节）")
        with open(manifest_path, "r", encoding="utf-8") as f:
            raw = f.read()
        return cls.from_dict(json.loads(raw), source=manifest_path)

    @classmethod
    def from_dict(cls, data: Any, source: str = "") -> "PluginManifest":
        """校验任意来源的 manifest 数据（上传 ZIP / URL / 磁盘扫描共用同一闸门）。"""
        if not isinstance(data, dict):
            raise PluginManifestError("manifest 必须是 JSON 对象")
        unknown = set(data.keys()) - _ALLOWED_KEYS
        if unknown:
            raise PluginManifestError(f"manifest 包含未知字段: {sorted(unknown)}")
        # 必填字段
        for key in ("id", "name", "version", "runtime", "entry", "api_version", "permissions"):
            if key not in data:
                raise PluginManifestError(f"manifest 缺少必填字段: {key}")
        plugin_id = str(data["id"]).strip().lower()
        if plugin_id != str(data["id"]).strip() or not _ID_RE.fullmatch(plugin_id):
            raise PluginManifestError(
                "插件 id 只能为小写字母/数字/下划线/短横线（小写字母开头，≤32 字符）")
        name = str(data["name"]).strip()
        if not name or len(name) > MAX_NAME_LEN:
            raise PluginManifestError(f"插件 name 必须为 1~{MAX_NAME_LEN} 字符")
        version = str(data["version"]).strip()
        if not _VERSION_RE.fullmatch(version):
            raise PluginManifestError("插件 version 必须为 x.y.z 格式")
        runtime = str(data["runtime"]).strip().lower()
        if runtime not in _RUNTIMES:
            raise PluginManifestError(f"runtime 非法（可选: {'/'.join(_RUNTIMES)}），当前: {runtime!r}")
        # platform/arch 仅 exec 有意义（声明宿主约束）；其余 runtime 声明即拒绝，避免歧义
        platform_name = str(data.get("platform") or "any").strip().lower()
        arch_name = str(data.get("arch") or "any").strip().lower()
        if ("platform" in data or "arch" in data) and runtime != "exec":
            raise PluginManifestError("platform/arch 仅 runtime=exec 的插件允许声明")
        if platform_name not in _PLATFORMS:
            raise PluginManifestError(
                f"platform 非法（可选: {'/'.join(_PLATFORMS)}），当前: {platform_name!r}")
        if arch_name not in _ARCHS:
            raise PluginManifestError(
                f"arch 非法（可选: {'/'.join(_ARCHS)}），当前: {arch_name!r}")
        entry = str(data["entry"]).strip()
        if runtime in ("python", "node", "exec"):
            if not _ENTRY_RE.fullmatch(entry):
                raise PluginManifestError(
                    "entry 非法路径：必须是相对路径文件名（仅字母/数字/下划线/点/短横线/斜杠，"
                    "禁止绝对路径与 .. 段）")
            if entry.startswith("/") or "\\" in entry or ".." in entry.split("/"):
                raise PluginManifestError("entry 包含非法路径（绝对路径/.. /反斜杠）")
        else:
            # json 声明式：entry 可空（规则在 manifest.declarations 内）
            if entry and (not _ENTRY_RE.fullmatch(entry) or "\\" in entry or ".." in entry.split("/")):
                raise PluginManifestError("json 插件的 entry 若填写必须是安全相对路径")
            entry = entry or ""
        api_version = str(data["api_version"]).strip()
        if api_version not in _API_VERSIONS:
            raise PluginManifestError(f"api_version 仅支持: {', '.join(_API_VERSIONS)}")
        raw_perms = data["permissions"]
        if not isinstance(raw_perms, list):
            raise PluginManifestError("permissions 必须是数组")
        if len(raw_perms) > MAX_PERMISSIONS:
            raise PluginManifestError(f"permissions 超过上限（{MAX_PERMISSIONS} 项）")
        perms: List[str] = []
        for p in raw_perms:
            p = str(p).strip().lower()
            # plugin.call.<target>[.<method>] 是动态键（任务书第 4 份 §十四）：由
            # is_call_permission 校验形状，其余权限必须精确命中 ALL_PERMISSIONS
            if p not in ALL_PERMISSIONS and not is_call_permission(p):
                raise PluginManifestError(f"权限 '{p}' 不在允许列表内")
            if p not in perms:
                perms.append(p)
        author = str(data.get("author") or "").strip()[:MAX_AUTHOR_LEN]
        description = str(data.get("description") or "").strip()[:MAX_DESC_LEN]
        config_raw = data.get("config", {})
        if not isinstance(config_raw, dict):
            raise PluginManifestError("config 必须是 JSON 对象")
        try:
            config_text = json.dumps(config_raw, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raise PluginManifestError("config 必须可 JSON 序列化") from None
        if len(config_text) > MAX_CONFIG_CHARS:
            raise PluginManifestError(f"config 过大（> {MAX_CONFIG_CHARS} 字符）")
        declarations: List[Dict[str, Any]] = []
        if "declarations" in data:
            if runtime != "json":
                raise PluginManifestError("declarations 仅 runtime=json 的声明式插件允许")
            declarations = cls._validate_declarations(data["declarations"])
        web_ui = cls._validate_web_ui(data.get("web_ui"))
        return cls(
            id=plugin_id, name=name, version=version, runtime=runtime, entry=entry,
            api_version=api_version, permissions=perms, author=author,
            description=description, config=config_raw,
            declarations=declarations, web_ui=web_ui,
            platform=platform_name, arch=arch_name,
        )

    def matches_host(self) -> Tuple[bool, str]:
        """exec runtime：宿主平台/架构是否满足本包声明（any = 通配）。"""
        if self.runtime != "exec":
            return True, ""
        host_p, host_a = host_platform(), host_arch()
        if self.platform != "any" and self.platform != host_p:
            return False, f"该插件包面向 {self.platform}，当前宿主为 {host_p}"
        if self.arch != "any" and self.arch != host_a:
            return False, f"该插件包架构为 {self.arch}，当前宿主为 {host_a}"
        return True, ""

    _PAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

    @staticmethod
    def _validate_web_ui(raw: Any) -> Optional[Dict[str, Any]]:
        """Plugin WebUI 声明（**只做加法**，旧字段语义不变）。

        三种页面形态（**只做加法**）：
        - **HTML 页面**（新，推荐）：`pages[].file` 指向插件 webui 根内的 `.html` 文件，
          由 `webui_loader` + `webui_security` 加载与净化；
        - **插件渲染页**（WebUI Protocol）：`pages[].render = "plugin"`，HTML 由插件经
          `webui.page` 提供（同样先净化再替换受控变量）；
        - **DSL 页面**（旧，compat）：不写 `file` / `render`，仍由 `web_ui.entry` hook 返回 DSL dict。

        未知字段一律拒绝；页面路径在此处就做**静态校验**（绝对路径 / `..` / 反斜杠 / 非法扩展名
        在加载前就被拒，而不是等到 HTTP 请求时）。
        """
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise PluginManifestError("web_ui 必须是对象")
        unknown = set(raw.keys()) - {"pages", "entry", "static"}
        if unknown:
            raise PluginManifestError(f"web_ui 含未知字段: {sorted(unknown)}")
        entry = str(raw.get("entry") or "webui_page")
        if not re.fullmatch(r"^[a-z_][a-z0-9_]{0,63}$", entry):
            raise PluginManifestError("web_ui.entry 必须是合法函数名")
        declared_static = raw.get("static")
        static_dir: Optional[str] = None
        if declared_static is not None:
            static_dir = str(declared_static).strip()
            parts = static_dir.split("/")
            if (not static_dir or static_dir.startswith("/") or "\\" in static_dir
                    or any(p in ("", ".", "..") for p in parts)):
                raise PluginManifestError("web_ui.static 必须是插件内的相对目录（不允许 .. / 绝对路径）")
        pages_raw = raw.get("pages")
        if not isinstance(pages_raw, list) or not pages_raw:
            raise PluginManifestError("web_ui.pages 必须是非空数组")
        if len(pages_raw) > 8:
            raise PluginManifestError("web_ui.pages 上限 8 个页面")
        pages = []
        for i, pg in enumerate(pages_raw):
            if not isinstance(pg, dict):
                raise PluginManifestError(f"web_ui.pages[{i}] 必须是对象")
            pk = set(pg.keys()) - {"id", "title", "description", "file", "render"}
            if pk:
                raise PluginManifestError(f"web_ui.pages[{i}] 含未知字段: {sorted(pk)}")
            pid = str(pg.get("id", "")).strip()
            if not PluginManifest._PAGE_ID_RE.fullmatch(pid):
                raise PluginManifestError(f"web_ui.pages[{i}].id 非法（小写字母开头 ≤32）")
            title = str(pg.get("title", "")).strip()
            if not title or len(title) > 64:
                raise PluginManifestError(f"web_ui.pages[{i}].title 必须 1~64 字符")
            desc = str(pg.get("description", "")).strip()[:300]
            record = {"id": pid, "title": title, "description": desc}
            file_rel = pg.get("file")
            render = str(pg.get("render") or "").strip()
            if render and render not in ("file", "plugin"):
                raise PluginManifestError(
                    f"web_ui.pages[{i}].render 只支持 'file' / 'plugin'（收到 {render!r}）")
            if render == "plugin":
                if file_rel is not None:
                    raise PluginManifestError(
                        f"web_ui.pages[{i}] 不能同时声明 file 与 render=plugin（二选一）")
                record["render"] = "plugin"
            elif file_rel is not None:
                try:
                    record["file"] = validate_relative(file_rel, PAGE_EXTS,
                                                       field=f"web_ui.pages[{i}].file")
                except PluginWebuiPathError as exc:
                    raise PluginManifestError(str(exc)) from None
            pages.append(record)
        result: Dict[str, Any] = {"entry": entry, "pages": pages}
        if static_dir:
            result["static"] = static_dir
        return result

    @staticmethod
    def _validate_declarations(raw: Any) -> List[Dict[str, Any]]:
        """声明式插件规则校验（仅在进程内做模板替换与动作转发，绝不执行代码）。"""
        if not isinstance(raw, list):
            raise PluginManifestError("declarations 必须是数组")
        if len(raw) > MAX_DECLARATIONS:
            raise PluginManifestError(f"declarations 超过上限（{MAX_DECLARATIONS} 条）")
        result: List[Dict[str, Any]] = []
        for i, rule in enumerate(raw):
            if not isinstance(rule, dict):
                raise PluginManifestError(f"declarations[{i}] 必须是对象")
            event = str(rule.get("event") or "").strip()
            if event not in ("message", "group_message", "notice"):
                raise PluginManifestError(f"declarations[{i}] event 非法: {event!r}")
            match = rule.get("match", {})
            if not isinstance(match, dict):
                raise PluginManifestError(f"declarations[{i}] match 必须是对象")

            def _validate_match(node: Any, label: str, depth: int = 0) -> None:
                if not isinstance(node, dict):
                    raise PluginManifestError(f"{label} 必须是对象")
                if depth > 4:
                    raise PluginManifestError(f"{label} 嵌套过深（上限 4 层）")
                flat = ("text_contains", "text_prefix", "text_exact", "text_suffix",
                        "text_regex", "command", "args", "user_id", "group_id")
                for key, value in node.items():
                    if key in ("any_of", "all_of"):
                        if not isinstance(value, list) or not value or len(value) > 16:
                            raise PluginManifestError(f"{label}.{key} 必须是非空数组（≤16 项）")
                        for j, sub in enumerate(value):
                            _validate_match(sub, f"{label}.{key}[{j}]", depth + 1)
                        continue
                    if key == "not":
                        _validate_match(value, f"{label}.not", depth + 1)
                        continue
                    if key not in flat:
                        raise PluginManifestError(f"{label}.{key} 不支持")
                    if key == "args":
                        if (not isinstance(value, list) or len(value) > 16
                                or any(not isinstance(a, str) or len(a) > 200 for a in value)):
                            raise PluginManifestError(
                                f"{label}.args 必须是 ≤16 项的字符串数组（每项 ≤200 字符）")
                        continue
                    if key in ("user_id", "group_id") and not isinstance(value, int):
                        raise PluginManifestError(f"{label}.{key} 必须是整数")
                    if key in ("text_exact", "text_suffix", "text_contains", "text_prefix",
                               "command", "text_regex") and not isinstance(value, str):
                        raise PluginManifestError(f"{label}.{key} 必须是字符串")
                    if key == "text_regex":
                        import re as _re
                        try:
                            _re.compile(value)
                        except _re.error as e:
                            raise PluginManifestError(f"{label}.text_regex 非法正则: {e}") from None
                        if not regex_is_safe(value):
                            raise PluginManifestError(f"{label}.text_regex 存在 ReDoS 风险（拒绝嵌套量词）")
                    if len(str(value)) > 200:
                        raise PluginManifestError(f"{label}.{key} 过长")

            _validate_match(match, f"declarations[{i}].match")
            priority = rule.get("priority", 0)
            if not isinstance(priority, int) or not (-1000 <= priority <= 1000):
                raise PluginManifestError(f"declarations[{i}] priority 必须是 -1000~1000 的整数")
            stop = rule.get("stop", False)
            if not isinstance(stop, bool):
                raise PluginManifestError(f"declarations[{i}] stop 必须是布尔值")
            actions = rule.get("actions")
            if not isinstance(actions, list) or not actions:
                raise PluginManifestError(f"declarations[{i}] 必须有 actions 数组")
            if len(actions) > 4:
                raise PluginManifestError(f"declarations[{i}] actions 超过 4 条")
            for j, act in enumerate(actions):
                if not isinstance(act, dict) or not str(act.get("type") or "").strip():
                    raise PluginManifestError(f"declarations[{i}].actions[{j}] 必须是含 type 的对象")
            result.append({"event": event, "match": match, "actions": actions,
                           "priority": priority, "stop": stop})
        return result

    # ---------- 序列化 ----------
    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id, "name": self.name, "version": self.version,
            "runtime": self.runtime, "entry": self.entry,
            "api_version": self.api_version, "permissions": list(self.permissions),
        }
        if self.author:
            data["author"] = self.author
        if self.description:
            data["description"] = self.description
        if self.config:
            data["config"] = self.config
        if self.declarations:
            data["declarations"] = self.declarations
        if self.web_ui:
            data["web_ui"] = self.web_ui
        if self.runtime == "exec":
            data["platform"] = self.platform
            data["arch"] = self.arch
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<PluginManifest {self.id}@{self.version} {self.runtime}>"
