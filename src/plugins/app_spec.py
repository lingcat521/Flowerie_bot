"""应用清单与服务契约解析层（§6.3「包、接口和锁文件」，阶段五地基）。

在既有插件 manifest（`src/plugins/manifest.py`，api_version="1"）之上新增**应用级**清单与
服务契约，只做**解析、校验与冲突检测**，不包含任何安装/激活/执行逻辑：

- `parse_app_manifest`：解析应用作者的 `flowerie.app.json`（§6.3：入口组件、具体组件版本、
  接口绑定）；`parse_services_descriptor`：解析组件作者的可选 `services.json`
  （提供或需要的服务、接口主版本、方法、输入与返回结构）。
- `contract_digest` / `app_manifest_digest`：规范化（递归排序键）后的 sha256 摘要，
  供 `flowerie.lock.json` 记录契约摘要（§6.3「确定性」：另一台同平台机器可离线复现）。
- `resolve_bindings`：纯函数冲突检测（§6.3「确定性」：缺少组件、必需依赖成环、绑定有歧义
  或平台产物不匹配时，安装页直接列出冲突链）。

本 wave 的边界（后续装配层负责）：**不做**权限/授权核对（§6.3「权限和归属」）、平台产物
匹配（§6.3「部署范围」）与版本解析/升级差异；`ResolveResult.platform_artifacts` 为预留字段，
本次恒为空 dict。`flowerie.app.json` 已知字段以外的顶层键（如将来的平台产物声明）不拒绝、
不解释，原样保存在 `AppManifest.extras` 并计入应用摘要，供装配层消费。

安全：本模块只做校验与数据表达；非法输入一律抛出结构化 `AppSpecError`（ValueError 子类，
消息含定位：哪个字段、为什么），永不吞异常。
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

APP_MANIFEST_FORMAT = 1                      # flowerie.app.json 的唯一受支持 format
# 服务名校验刻意**不用正则**：点分段落的 「量词套量词」形状（(\.[a-z0-9_]+)+）
# 会被 ReDoS 守卫（tests/test_code_scanning_redos.py）判为回溯歧义 risk。
# 改为 split 逐段校验，语义完全等价且无回溯。
_SERVICE_NAME_MIN_SEGMENTS = 2               # flowerie.journal.layout 至少两段
_APP_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")                  # group_journal（与插件 id 同形）
_COMPONENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")            # editor_py / layout_ts
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")                         # 1.0.0
_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")             # layout
_METHOD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")       # render


def _is_valid_service_name(name: str) -> bool:
    """服务名形如 ``flowerie.journal.layout``：≥2 个点分段，每段 ``[a-z][a-z0-9_]*``。

    非正则实现（见模块顶部注释）：split 后逐段字符校验，O(n) 无回溯。
    """
    if not name or name.strip() != name or name.startswith(".") or name.endswith("."):
        return False
    parts = name.split(".")
    if len(parts) < _SERVICE_NAME_MIN_SEGMENTS:
        return False
    for part in parts:
        if not part or not (part[0].isascii() and part[0].islower() and (part[0].isalpha())):
            return False
        for ch in part[1:]:
            if not (ch.isascii() and (ch.islower() or ch.isdigit() or ch == "_")):
                return False
    return True

MAX_BINDINGS = 64                        # 绑定条数上限
MAX_COMPONENTS = 64                      # 组件数上限
MAX_INTERFACES = 32                      # services.json 单侧（provides/requires）接口数上限
MAX_METHODS = 64                         # 单接口方法数上限
MAX_SCHEMA_CHARS = 32 * 1024             # 单个 params_schema / returns_schema 序列化上限

# flowerie.app.json 的已知顶层字段；其余键进 extras（装配层消费）
_APP_MANIFEST_KEYS = frozenset({
    "format", "id", "version", "entry_component", "components", "bindings",
})

# 冲突类型（§6.3「确定性」：安装页直接列出冲突链）
KIND_MISSING_SERVICE = "missing_service"          # 缺少提供方
KIND_AMBIGUOUS_BINDING = "ambiguous_binding"      # 绑定有歧义（多候选且未显式选择）
KIND_MAJOR_MISMATCH = "major_mismatch"            # 接口主版本不符
KIND_CYCLE = "cycle"                               # 必需依赖成环（含自环）


class AppSpecError(ValueError):
    """应用清单 / 服务契约解析失败：携带字段定位与原因，可直接给安装页展示。

    - ``field``：出错字段路径，如 ``bindings[0].major``；
    - ``reason``：人话原因。
    """

    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


@dataclass(frozen=True)
class ServiceMethod:
    """接口方法（§6.3 services.json：方法名、输入与返回结构）。

    - ``params_schema`` / ``returns_schema``：宽松 JSON schema 字典——本层只保证是
      dict 且可 JSON 序列化，不做完整 JSON Schema 验证；缺省为 None。
    """

    name: str
    params_schema: dict[str, Any] | None = None
    returns_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class ServiceInterface:
    """接口声明：服务名 + 主版本 + 方法集合。"""

    service: str
    major: int
    methods: tuple[ServiceMethod, ...] = ()


@dataclass(frozen=True)
class ServicesDescriptor:
    """组件的 `services.json` 解析结果（可选文件，§6.3）。

    - ``provides``：本组件提供的服务列表；
    - ``requires``：本组件需要的服务列表。
    """

    provides: tuple[ServiceInterface, ...] = ()
    requires: tuple[ServiceInterface, ...] = ()

    def find_provides(self, service: str) -> tuple[ServiceInterface, ...]:
        """返回本组件提供的同名接口（可能有多个主版本）。"""
        return tuple(i for i in self.provides if i.service == service)

    def find_requires(self, service: str) -> tuple[ServiceInterface, ...]:
        """返回本组件需要的同名接口。"""
        return tuple(i for i in self.requires if i.service == service)


@dataclass(frozen=True)
class AppBinding:
    """应用清单中的接口绑定（§6.3 示例的 bindings[] 条目）。

    consumer 以 alias 调用 provider 提供的 service（主版本 major）；
    对应 `services.call("layout", "render", draft)`（§6.3「绑定和调用」）。
    """

    consumer: str
    alias: str
    service: str
    major: int
    provider: str


@dataclass(frozen=True)
class AppManifest:
    """`flowerie.app.json` 解析结果（§6.3 示例）。

    - ``format``：清单格式版本，当前仅 1；
    - ``id`` / ``version``：应用 id（与插件 id 同形）与应用版本（x.y.z）；
    - ``entry_component``：入口组件（必须在 components 内）；
    - ``components``：组件 id → 组件版本（精确版本，§6.3「确定性」）；
    - ``bindings``：接口绑定列表；
    - ``extras``：已知字段以外的顶层键（如将来的平台产物声明），原样保留并计入摘要。
    """

    format: int
    id: str
    version: str
    entry_component: str
    components: dict[str, str]
    bindings: tuple[AppBinding, ...] = ()
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedBinding:
    """解析成功的绑定：消费方以 alias 调用提供方的服务（版本取自应用清单）。"""

    consumer: str
    alias: str
    service: str
    major: int
    provider: str
    consumer_version: str = ""
    provider_version: str = ""


@dataclass(frozen=True)
class ConflictError:
    """冲突（§6.3「确定性」：安装页直接列出冲突链）。

    - ``kind``：missing_service | ambiguous_binding | major_mismatch | cycle；
    - ``components``：涉及的组件 id；
    - ``service``：涉及的服务名（cycle 时为空）；
    - ``candidates``：候选提供方（ambiguous_binding / major_mismatch 时列出，供安装页展示）；
    - ``chain``：环路径（cycle 专用，如 ``("a", "b", "a")``）。
    """

    kind: str
    message: str
    components: tuple[str, ...] = ()
    service: str = ""
    candidates: tuple[str, ...] = ()
    chain: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolveResult:
    """resolve_bindings 的结果。

    - ``ok``：无冲突；
    - ``bindings``：解析成功的绑定（按 (consumer, service) 去重）；
    - ``errors``：冲突链（可直接给安装页展示）；
    - ``platform_artifacts``：**预留字段**（平台产物匹配归后续装配层），本次恒为空 dict。
    """

    ok: bool
    bindings: tuple[ResolvedBinding, ...] = ()
    errors: tuple[ConflictError, ...] = ()
    platform_artifacts: dict[str, Any] = field(default_factory=dict)


def _expect_dict(data: Any, path: str) -> dict:
    if not isinstance(data, dict):
        raise AppSpecError(path, f"必须是 JSON 对象（实际类型: {type(data).__name__}）")
    return data


def _require_key(data: dict, key: str, path: str) -> Any:
    if key not in data:
        raise AppSpecError(path, f"缺少必填字段 '{key}'")
    return data[key]


def _parse_service_name(value: Any, path: str) -> str:
    """服务名形如 flowerie.journal.layout：两段及以上、小写字母/数字/下划线、点分隔。"""
    if not isinstance(value, str):
        raise AppSpecError(path, f"服务名必须是字符串（实际类型: {type(value).__name__}）")
    name = value.strip()
    if not _is_valid_service_name(name):
        raise AppSpecError(path, f"服务名 {value!r} 非法（应形如 'flowerie.journal.layout'："
                                 "两段及以上小写字母/数字/下划线、点分隔）")
    return name


def _parse_major(value: Any, path: str) -> int:
    """接口主版本：正整数（bool 视为非法，避免 True 被当成 1）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppSpecError(path, f"主版本必须是整数（实际值: {value!r}）")
    if value < 1:
        raise AppSpecError(path, f"主版本必须是正整数（实际值: {value!r}）")
    return value


def _parse_version(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise AppSpecError(path, f"版本必须是 x.y.z 格式字符串（实际值: {value!r}）")
    version = value.strip()
    if not _VERSION_RE.fullmatch(version):
        raise AppSpecError(path, f"版本 {value!r} 非法（必须为 x.y.z 格式）")
    return version


def _parse_component_id(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise AppSpecError(path, f"组件 id 必须是字符串（实际类型: {type(value).__name__}）")
    cid = value.strip()
    if not _COMPONENT_ID_RE.fullmatch(cid):
        raise AppSpecError(path, f"组件 id {value!r} 非法（小写字母开头，仅小写字母/数字/"
                                 "下划线/短横线，≤63 字符）")
    return cid


def _parse_alias(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise AppSpecError(path, f"alias 必须是字符串（实际类型: {type(value).__name__}）")
    alias = value.strip()
    if not _ALIAS_RE.fullmatch(alias):
        raise AppSpecError(path, f"alias {value!r} 非法（字母/下划线开头，仅字母/数字/"
                                 "下划线，≤63 字符）")
    return alias


def _parse_schema(value: Any, path: str) -> dict[str, Any] | None:
    """宽松 JSON schema：必须是 dict 且可 JSON 序列化（不做完整 JSON Schema 验证）。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AppSpecError(path, f"schema 必须是 JSON 对象（实际类型: {type(value).__name__}）")
    try:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise AppSpecError(path, f"schema 含无法序列化的键或值: {exc}") from exc
    if len(payload) > MAX_SCHEMA_CHARS:
        raise AppSpecError(path, f"schema 过大（> {MAX_SCHEMA_CHARS} 字符）")
    return dict(value)


def _parse_interfaces(value: Any, path: str) -> tuple[ServiceInterface, ...]:
    """解析 provides / requires 接口声明列表。"""
    if not isinstance(value, list):
        raise AppSpecError(path, f"必须是数组（实际类型: {type(value).__name__}）")
    if len(value) > MAX_INTERFACES:
        raise AppSpecError(path, f"接口数超过上限（{MAX_INTERFACES}）")
    seen_services: set[str] = set()
    result: list[ServiceInterface] = []
    for idx, raw in enumerate(value):
        iface_path = f"{path}[{idx}]"
        raw = _expect_dict(raw, iface_path)
        service = _parse_service_name(_require_key(raw, "service", iface_path),
                                      f"{iface_path}.service")
        if service in seen_services:
            raise AppSpecError(f"{iface_path}.service",
                               f"接口 {service!r} 在 '{path}' 内重复声明")
        seen_services.add(service)
        major = _parse_major(_require_key(raw, "major", iface_path), f"{iface_path}.major")
        methods_raw = _require_key(raw, "methods", f"{iface_path}.methods")
        if not isinstance(methods_raw, list):
            raise AppSpecError(f"{iface_path}.methods", "必须是数组")
        if len(methods_raw) > MAX_METHODS:
            raise AppSpecError(f"{iface_path}.methods", f"方法数超过上限（{MAX_METHODS}）")
        seen_names: set[str] = set()
        methods: list[ServiceMethod] = []
        for m_idx, m_raw in enumerate(methods_raw):
            m_path = f"{iface_path}.methods[{m_idx}]"
            m_raw = _expect_dict(m_raw, m_path)
            name_raw = _require_key(m_raw, "name", f"{m_path}.name")
            if not isinstance(name_raw, str) or not _METHOD_NAME_RE.fullmatch(name_raw):
                raise AppSpecError(f"{m_path}.name",
                                   f"方法名 {name_raw!r} 非法（字母/下划线开头，仅字母/数字/下划线）")
            if name_raw in seen_names:
                raise AppSpecError(f"{m_path}.name", f"方法名 {name_raw!r} 重复")
            seen_names.add(name_raw)
            params_schema = _parse_schema(m_raw.get("params_schema"), f"{m_path}.params_schema")
            returns_schema = _parse_schema(m_raw.get("returns_schema"), f"{m_path}.returns_schema")
            methods.append(ServiceMethod(name=name_raw, params_schema=params_schema,
                                         returns_schema=returns_schema))
        result.append(ServiceInterface(service=service, major=major, methods=tuple(methods)))
    return tuple(result)


def parse_app_manifest(data: dict) -> AppManifest:
    """解析并严格校验 `flowerie.app.json`（§6.3 示例）。

    校验规则：format==1；id/version 合法；entry_component 必须在 components 里；
    每个 binding 的 consumer/provider 必须在 components 里；alias 在同一 consumer 内唯一；
    service 名形如 "flowerie.journal.layout"；major 是正整数。
    非法输入抛 ``AppSpecError``（消息含字段定位与原因），永不吞异常。
    """
    if not isinstance(data, dict):
        raise AppSpecError("$", f"flowerie.app.json 必须是 JSON 对象（实际类型: "
                                f"{type(data).__name__}）")
    fmt = _require_key(data, "format", "format")
    if isinstance(fmt, bool) or not isinstance(fmt, int):
        raise AppSpecError("format", f"format 必须是整数（实际值: {fmt!r}）")
    if fmt != APP_MANIFEST_FORMAT:
        raise AppSpecError("format", f"仅支持 format={APP_MANIFEST_FORMAT}（实际值: {fmt!r}）")
    app_id_raw = _require_key(data, "id", "id")
    if not isinstance(app_id_raw, str):
        raise AppSpecError("id", f"应用 id 必须是字符串（实际类型: {type(app_id_raw).__name__}）")
    app_id = app_id_raw.strip()
    if not _APP_ID_RE.fullmatch(app_id):
        raise AppSpecError("id", f"应用 id {app_id_raw!r} 非法（小写字母开头，仅小写字母/"
                                 "数字/下划线/短横线，≤63 字符）")
    version = _parse_version(_require_key(data, "version", "version"), "version")
    components_raw = _require_key(data, "components", "components")
    components_raw = _expect_dict(components_raw, "components")
    if not components_raw:
        raise AppSpecError("components", "components 不能为空（至少需要入口组件）")
    if len(components_raw) > MAX_COMPONENTS:
        raise AppSpecError("components", f"组件数超过上限（{MAX_COMPONENTS}）")
    components: dict[str, str] = {}
    for cid_raw, ver_raw in components_raw.items():
        cid = _parse_component_id(cid_raw, f"components.{cid_raw}")
        components[cid] = _parse_version(ver_raw, f"components.{cid}")
    entry = _parse_component_id(_require_key(data, "entry_component", "entry_component"),
                                "entry_component")
    if entry not in components:
        raise AppSpecError("entry_component",
                           f"入口组件 {entry!r} 不在 components 内（可用: "
                           f"{sorted(components)})")
    bindings_raw = _require_key(data, "bindings", "bindings")
    if not isinstance(bindings_raw, list):
        raise AppSpecError("bindings", "bindings 必须是数组")
    if len(bindings_raw) > MAX_BINDINGS:
        raise AppSpecError("bindings", f"绑定数超过上限（{MAX_BINDINGS}）")
    aliases: dict[str, set[str]] = {}
    bindings: list[AppBinding] = []
    for idx, raw in enumerate(bindings_raw):
        b_path = f"bindings[{idx}]"
        raw = _expect_dict(raw, b_path)
        consumer = _parse_component_id(_require_key(raw, "consumer", f"{b_path}.consumer"),
                                       f"{b_path}.consumer")
        alias = _parse_alias(_require_key(raw, "alias", f"{b_path}.alias"), f"{b_path}.alias")
        service = _parse_service_name(_require_key(raw, "service", f"{b_path}.service"),
                                      f"{b_path}.service")
        major = _parse_major(_require_key(raw, "major", f"{b_path}.major"), f"{b_path}.major")
        provider = _parse_component_id(_require_key(raw, "provider", f"{b_path}.provider"),
                                       f"{b_path}.provider")
        if consumer not in components:
            raise AppSpecError(f"{b_path}.consumer",
                               f"consumer {consumer!r} 不在 components 内（可用: "
                               f"{sorted(components)})")
        if provider not in components:
            raise AppSpecError(f"{b_path}.provider",
                               f"provider {provider!r} 不在 components 内（可用: "
                               f"{sorted(components)})")
        owned = aliases.setdefault(consumer, set())
        if alias in owned:
            raise AppSpecError(f"{b_path}.alias",
                               f"alias {alias!r} 在 consumer {consumer!r} 内重复")
        owned.add(alias)
        bindings.append(AppBinding(consumer=consumer, alias=alias, service=service,
                                   major=major, provider=provider))
    extras = {k: v for k, v in data.items() if k not in _APP_MANIFEST_KEYS}
    return AppManifest(format=fmt, id=app_id, version=version, entry_component=entry,
                       components=components, bindings=tuple(bindings), extras=extras)


def parse_services_descriptor(data: dict) -> ServicesDescriptor:
    """解析组件的可选 `services.json`（§6.3）：provides / requires 各自为接口声明。

    接口声明为 ``{service, major, methods: [{name, params_schema, returns_schema}]}``。
    校验：方法名不重复、同一侧服务名不重复、schema 是合法 JSON 值（dict 且可序列化，
    不做完整 JSON Schema 验证）。非法输入抛 ``AppSpecError``（含字段定位）。
    """
    if not isinstance(data, dict):
        raise AppSpecError("$", f"services.json 必须是 JSON 对象（实际类型: "
                                f"{type(data).__name__}）")
    provides = _parse_interfaces(data.get("provides", []), "provides")
    requires = _parse_interfaces(data.get("requires", []), "requires")
    return ServicesDescriptor(provides=provides, requires=requires)


def _canonicalize(obj: Any) -> Any:
    """递归排序字典键，保证序列化与键顺序无关（摘要确定性的基础）。"""
    if isinstance(obj, dict):
        return {k: _canonicalize(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(v) for v in obj]
    return obj


def _digest(obj: Any) -> str:
    payload = json.dumps(_canonicalize(obj), ensure_ascii=False, separators=(",", ":"),
                         sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _interface_to_dict(iface: ServiceInterface) -> dict[str, Any]:
    return {
        "service": iface.service,
        "major": iface.major,
        "methods": [
            {"name": m.name, "params_schema": m.params_schema, "returns_schema": m.returns_schema}
            for m in iface.methods
        ],
    }


def contract_digest(desc: ServicesDescriptor) -> str:
    """接口契约摘要：sha256，按规范化（递归排序键）字典序列化计算。

    用于 `flowerie.lock.json` 记录契约摘要（§6.3「确定性」：首版要求服务主版本和
    契约摘要一致；另一台同平台机器可用相同产物离线复现）。
    """
    if not isinstance(desc, ServicesDescriptor):
        raise AppSpecError("$", f"contract_digest 需要 ServicesDescriptor（实际类型: "
                                f"{type(desc).__name__}）")
    return _digest({
        "provides": [_interface_to_dict(i) for i in desc.provides],
        "requires": [_interface_to_dict(i) for i in desc.requires],
    })


def app_manifest_digest(manifest: AppManifest) -> str:
    """应用清单摘要（锁文件用）：sha256，规范化字典序列化，同输入恒等。

    已知字段以外的顶层键（extras，如将来的平台产物声明）一并计入摘要，
    保证清单内容的任何变化都会改变摘要值。
    """
    if not isinstance(manifest, AppManifest):
        raise AppSpecError("$", f"app_manifest_digest 需要 AppManifest（实际类型: "
                                f"{type(manifest).__name__}）")
    canonical: dict[str, Any] = {
        "format": manifest.format,
        "id": manifest.id,
        "version": manifest.version,
        "entry_component": manifest.entry_component,
        "components": dict(manifest.components),
        "bindings": [
            {"consumer": b.consumer, "alias": b.alias, "service": b.service,
             "major": b.major, "provider": b.provider}
            for b in manifest.bindings
        ],
    }
    canonical.update(manifest.extras)
    return _digest(canonical)


def _normalize_cycle(chain: list[str]) -> tuple[str, ...]:
    """把环路径旋转到最小元素开头，用于环去重（chain 形如 ["a", "b", "a"]）。"""
    core = chain[:-1]
    if len(core) > 1:
        pivot = core.index(min(core))
        core = core[pivot:] + core[:pivot]
    return tuple(core)


def _find_cycles(nodes: list[str], adjacency: dict[str, list[str]]) -> list[list[str]]:
    """DFS 三色标记找环（含自环），返回形如 ["a", "b", "a"] 的环路径列表。"""
    color = {n: 0 for n in nodes}
    stack: list[str] = []
    seen: set[tuple[str, ...]] = set()
    cycles: list[list[str]] = []

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for neighbor in adjacency.get(node, []):
            if neighbor not in color:
                continue
            if color[neighbor] == 1:
                start = stack.index(neighbor)
                chain = stack[start:] + [neighbor]
                key = _normalize_cycle(chain)
                if key not in seen:
                    seen.add(key)
                    cycles.append(chain)
            elif color[neighbor] == 0:
                visit(neighbor)
        stack.pop()
        color[node] = 2

    for node in nodes:
        if color[node] == 0:
            visit(node)
    return cycles


def resolve_bindings(manifest: AppManifest,
                     component_services: dict[str, ServicesDescriptor]) -> ResolveResult:
    """纯函数冲突检测（§6.3「确定性」）。

    - 每个 requires 必须有恰好一个 provides 满足 service 名相同且 major 相等：
      多匹配 → ``ambiguous_binding``（除非清单绑定显式指定了提供方）；
      零匹配 → ``missing_service``；存在同名不同主版本的提供方 → ``major_mismatch``。
    - 依赖图按 consumer→provider 边做环检测（含自环）→ ``cycle``，列出环路径。
    - **不做**权限/平台产物/版本解析（后续装配层的任务）；
      ``ResolveResult.platform_artifacts`` 为预留字段，本次恒为空 dict。

    ``component_services`` 为「组件 id → 该组件 services.json 解析结果」；
    不在 ``manifest.components`` 内的条目被忽略（不属于本应用）。
    """
    if not isinstance(manifest, AppManifest):
        raise AppSpecError("$", f"resolve_bindings 需要 AppManifest（实际类型: "
                                f"{type(manifest).__name__}）")
    for cid, desc in component_services.items():
        if not isinstance(desc, ServicesDescriptor):
            raise AppSpecError("component_services",
                               f"组件 {cid!r} 的描述符类型错误（需要 ServicesDescriptor，"
                               f"实际: {type(desc).__name__}）")

    errors: list[ConflictError] = []
    resolved: dict[tuple[str, str], ResolvedBinding] = {}
    handled: set[tuple[str, str]] = set()   # 已在 requires 核对中处理过的（消费者, 服务）
    versions = manifest.components

    # 组件在清单内且带有 services.json 的描述符（缺失组件的 requires 无法核对）
    descs: dict[str, ServicesDescriptor] = {}
    for cid in manifest.components:
        desc = component_services.get(cid)
        if desc is not None:
            descs[cid] = desc

    # 1) 环检测（consumer→provider 边，含自环）——先于其他冲突，保证安装页优先看到结构性问题
    adjacency: dict[str, list[str]] = {cid: [] for cid in manifest.components}
    for binding in manifest.bindings:
        adjacency.setdefault(binding.consumer, []).append(binding.provider)
    for chain in _find_cycles(list(manifest.components), adjacency):
        loop = " → ".join(chain)
        errors.append(ConflictError(
            kind=KIND_CYCLE,
            message=f"必需依赖成环: {loop}",
            components=tuple(dict.fromkeys(chain[:-1])),
            chain=tuple(chain),
        ))

    def candidates_of(consumer: str, service: str, major: int) -> list[str]:
        """提供 service@major 的应用内候选组件（排除消费方自身）。"""
        return [
            cid for cid in manifest.components
            if cid != consumer and cid in descs
            and any(i.service == service and i.major == major for i in descs[cid].provides)
        ]

    def same_service_providers(consumer: str, service: str) -> list[tuple[str, int]]:
        """提供同名服务（任意主版本）的应用内组件及其主版本。"""
        return [
            (cid, i.major) for cid in manifest.components
            if cid != consumer and cid in descs
            for i in descs[cid].provides if i.service == service
        ]

    def record(binding: AppBinding, alias: str) -> None:
        resolved[(binding.consumer, binding.service)] = ResolvedBinding(
            consumer=binding.consumer, alias=alias, service=binding.service,
            major=binding.major, provider=binding.provider,
            consumer_version=versions.get(binding.consumer, ""),
            provider_version=versions.get(binding.provider, ""),
        )

    # 2) 逐组件核对 requires（消费者声明的需求必须被满足）
    for cid in manifest.components:
        desc = descs.get(cid)
        if desc is None:
            continue
        for req in desc.requires:
            candidates = candidates_of(cid, req.service, req.major)
            # 清单绑定（应用作者显式选择提供方，§6.3「确定性」：更换实现时在计划中显式选择）
            explicit = next((b for b in manifest.bindings
                             if b.consumer == cid and b.service == req.service), None)
            if explicit is not None:
                handled.add((cid, req.service))
                if explicit.major != req.major:
                    errors.append(ConflictError(
                        kind=KIND_MAJOR_MISMATCH,
                        message=f"组件 {cid} 声明需要 {req.service}@{req.major}，"
                                f"但清单绑定选择了 {explicit.major}（提供方 {explicit.provider}）",
                        components=(cid, explicit.provider), service=req.service,
                        candidates=(f"{explicit.provider}@{explicit.major}",),
                    ))
                    continue
                if explicit.provider == cid:
                    continue  # 自环已由环检测报告，不重复
                if explicit.provider in candidates:
                    record(explicit, explicit.alias)
                else:
                    provider_majors = sorted({str(i.major) for i in descs[explicit.provider].provides
                                             if i.service == req.service}) \
                        if explicit.provider in descs else []
                    if provider_majors:
                        errors.append(ConflictError(
                            kind=KIND_MAJOR_MISMATCH,
                            message=f"组件 {cid} 需要 {req.service}@{req.major}，"
                                    f"但清单绑定的提供方 {explicit.provider} 仅提供主版本: "
                                    f"{', '.join(provider_majors)}",
                            components=(cid, explicit.provider), service=req.service,
                            candidates=tuple(provider_majors),
                        ))
                    else:
                        errors.append(ConflictError(
                            kind=KIND_MISSING_SERVICE,
                            message=f"组件 {cid} 需要 {req.service}@{req.major}，"
                                    f"但清单绑定的提供方 {explicit.provider} 未声明提供该服务",
                            components=(cid, explicit.provider), service=req.service,
                        ))
                continue
            if not candidates:
                alt = sorted({f"{p}@{m}" for p, m in same_service_providers(cid, req.service)})
                if alt:
                    errors.append(ConflictError(
                        kind=KIND_MAJOR_MISMATCH,
                        message=f"组件 {cid} 需要 {req.service}@{req.major}，"
                                f"仅存在主版本不符的提供方（可用: {', '.join(alt)}）",
                        components=(cid, *(p for p, _ in same_service_providers(cid, req.service))),
                        service=req.service, candidates=tuple(alt),
                    ))
                else:
                    errors.append(ConflictError(
                        kind=KIND_MISSING_SERVICE,
                        message=f"组件 {cid} 需要 {req.service}@{req.major}，"
                                f"但应用内没有组件提供该服务",
                        components=(cid,), service=req.service,
                    ))
            elif len(candidates) > 1:
                errors.append(ConflictError(
                    kind=KIND_AMBIGUOUS_BINDING,
                    message=f"组件 {cid} 需要 {req.service}@{req.major}，"
                            f"存在多个候选提供方: {', '.join(sorted(candidates))}"
                            "（请在 flowerie.app.json 的 bindings 中显式选择）",
                    components=(cid, *sorted(candidates)), service=req.service,
                    candidates=tuple(sorted(candidates)),
                ))
            else:
                provider = candidates[0]
                record(AppBinding(consumer=cid, alias=req.service.rsplit(".", 1)[-1],
                                  service=req.service, major=req.major, provider=provider),
                       alias=req.service.rsplit(".", 1)[-1])

    # 3) 清单中未被 requires 覆盖的绑定（消费者未声明该需求或无 services.json）：
    #    提供方若声明了 provides，则必须与绑定一致，否则报冲突
    covered = set(resolved)  # 已解析的 (consumer, service) 键
    for binding in manifest.bindings:
        if (binding.consumer, binding.service) in covered | handled:
            continue
        if binding.provider in descs and not any(
                i.service == binding.service and i.major == binding.major
                for i in descs[binding.provider].provides):
            alt = sorted({f"{i.major}" for i in descs[binding.provider].provides
                          if i.service == binding.service})
            if alt:
                errors.append(ConflictError(
                    kind=KIND_MAJOR_MISMATCH,
                    message=f"清单绑定 {binding.consumer}.{binding.alias} → "
                            f"{binding.service}@{binding.major}，但提供方 "
                            f"{binding.provider} 仅提供主版本: {', '.join(alt)}",
                    components=(binding.consumer, binding.provider), service=binding.service,
                    candidates=tuple(alt),
                ))
            else:
                errors.append(ConflictError(
                    kind=KIND_MISSING_SERVICE,
                    message=f"清单绑定 {binding.consumer}.{binding.alias} → "
                            f"{binding.service}@{binding.major}，但提供方 "
                            f"{binding.provider} 未声明提供该服务",
                    components=(binding.consumer, binding.provider), service=binding.service,
                ))
            continue
        record(binding, binding.alias)

    return ResolveResult(ok=not errors, bindings=tuple(resolved.values()),
                         errors=tuple(errors), platform_artifacts={})
