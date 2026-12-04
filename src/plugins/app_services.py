"""``services.call(alias, method, params)`` 别名解析调用链（§6.3「绑定和调用」）。

需求映射（/storage/emulated/0/3.0.0.txt §6.3 三段）：

- **绑定和调用**：「``editor_py`` 调用拟议的 ``services.call("layout", "render", draft)``。
  宿主根据调用连接、当前应用修订和别名查到排版实例，先校验请求，再经 ``PluginBus``
  完成鉴权、定向调用和 trace 记录，最后校验返回值。」——本模块即宿主侧的编排层：
  解析（活动部署 + 修订一致性 + alias 绑定）→ 请求校验（方法声明 + params 类型）
  → ``PluginBus.call``（鉴权 / 定向调用 / trace 由总线承担，本层不做权限扩大）
  → 返回值校验（宽松结构比对）→ 会话范围核对（调用入口这一核对点）。
- **权限和归属**：「渲染器只拿到编辑插件实际传入的稿件。某群的授权在事件入口、
  跨插件调用和最终读写/发送时都核对。」——本层负责**跨插件调用**这一核对点：
  ``approved`` 集合由外部 ``approval_lookup`` 注入（默认空 = 最低权限，直接被总线
  以 PERMISSION_DENIED 拒绝）；会话范围（``scope_guard``）在调用入口核对。**本层
  不做**最终读写/发送核对（那是出站层的职责），只暴露 ``last_scope_check`` 供审计。
- **部署范围**：「每个应用部署同时激活一套版本，可选择生效的软件、账号及会话。」
  ——调用方上下文 ``ServiceCallContext`` 携带 deployment_id/revision 与 session_scope；
  §6.4 第 3 条「宿主只向新修订放行，拒绝旧实例的迟到动作」在本层落实为
  ``STALE_REVISION``（判定来源：``engine.load_active(app_id)`` 返回的**当前活动修订**
  与 ctx 携带的修订比对，deployment_id 与 revision 任一不一致即拒绝）。

隐私：``ServiceCallResult`` 只记录返回值的**结构摘要**（顶层键名 / 类型 / 数组长度），
**不记录 params 内容**（params 可能含用户稿件与群数据）；``error_message`` 亦不含 params。

复用边界（只读组合，不改动既有模块）：``PluginBus.call`` 提供响应模型 dict
（ok/error/result，含 PERMISSION_DENIED / 环路保护 / 超时 / 取消 / 统计），
``DeploymentEngine`` 仅用于 ``load_active`` 与部署绑定查询；两者均以注入方式传入，
运行期 duck-typing，便于测试桩替换。新入口经能力协商开放后由装配层挂接到
``plugin.call`` op；原有 v1 调用保持可用（本模块不碰 v1 路径）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable, Protocol

from src.plugins.app_spec import ResolvedBinding, ServicesDescriptor
from src.plugins.comm import make_request

if TYPE_CHECKING:  # 运行期 duck-typing，便于测试注入桩
    from src.plugins.app_deploy import DeploymentEngine
    from src.plugins.router import PluginBus

__all__ = [
    "SessionScope",
    "ServiceCallContext",
    "ServiceCallResult",
    "ComponentServicesProvider",
    "ServicesLookup",
    "ApprovalLookup",
    "ScopeGuard",
    "BindingLookup",
    "AppServices",
]

CODE_OK = "OK"
CODE_STALE_REVISION = "STALE_REVISION"            # §6.4 第 3 条：旧实例迟到调用
CODE_NO_ACTIVE_DEPLOYMENT = "NO_ACTIVE_DEPLOYMENT"
CODE_SCOPE_NOT_ALLOWED = "SCOPE_NOT_ALLOWED"      # §6.3：跨插件调用的会话范围核对
CODE_BINDING_NOT_FOUND = "BINDING_NOT_FOUND"
CODE_METHOD_NOT_DECLARED = "METHOD_NOT_DECLARED"
CODE_INVALID_PARAMS = "INVALID_PARAMS"
CODE_RESULT_SCHEMA_MISMATCH = "RESULT_SCHEMA_MISMATCH"
CODE_BUS_ERROR = "BUS_ERROR"                      # 总线响应缺 error 三件套时的兜底

DEFAULT_TIMEOUT_MS = 10000


@dataclass(frozen=True)
class SessionScope:
    """调用发生的会话范围（§6.3「部署范围」：授权对象绑定到软件、账号与允许的会话）。

    所有外部 ID 一律**不透明字符串**（保留前导零、超长数字、非数字 ID，§1 身份模型），
    本层不解释其含义，只按注入的 ``scope_guard`` 核对。
    """

    platform_id: str = ""
    account_id: str = ""
    conversation_type: str = ""        # group | private | channel | temp（不解释，只透传）
    external_id: str = ""              # 群号 / 用户号 / 频道号等外部会话 ID（不透明）
    scope_extra: str = ""              # 可选 tenant/channel/topic 归一化串

    def composite(self) -> str:
        """审计用的复合键（与 identity.SessionKey 同形，供 last_scope_check 记录）。"""
        return "|".join((self.platform_id, self.account_id, self.conversation_type,
                         self.external_id, self.scope_extra))


@dataclass(frozen=True)
class ServiceCallContext:
    """一次 ``services.call`` 的调用方上下文（§6.3「权限和归属」：归属 = 部署 + 组件 + 修订）。

    - ``caller_component``：发起调用的组件 id（对应绑定表 consumer_component）；
    - ``app_id`` / ``deployment_id`` / ``revision``：调用方所属部署与修订（§6.4 第 3 条
      的迟到动作判定依据）；
    - ``session_scope``：会话范围，跨插件调用核对点（§6.3）的输入。
    """

    caller_component: str
    app_id: str
    deployment_id: str
    revision: int
    session_scope: SessionScope = field(default_factory=SessionScope)


@dataclass(frozen=True)
class ServiceCallResult:
    """别名解析调用的统一结果（响应模型风格：失败也是结果，不抛异常，便于跨语言映射）。

    - ``code``：OK / STALE_REVISION / NO_ACTIVE_DEPLOYMENT / SCOPE_NOT_ALLOWED /
      BINDING_NOT_FOUND / METHOD_NOT_DECLARED / INVALID_PARAMS /
      RESULT_SCHEMA_MISMATCH，或 ``PluginBus`` 响应的错误码透传（PERMISSION_DENIED 等）；
    - ``resolved_binding``：解析命中的绑定（含 provider/consumer 版本，取自活动部署）；
    - ``scope_checked``：本次调用是否**通过**了会话范围核对（审计字段）；
    - ``result_shape``：返回值的结构摘要（顶层键名 / 类型 / 数组长度，**不含内容**）；
      无论成败均填写，供验收报告与排错使用。
    """

    ok: bool
    code: str
    result: Any = None
    error_message: str = ""
    trace_id: str = ""
    resolved_binding: ResolvedBinding | None = None
    scope_checked: bool = False
    duration_ms: float = 0.0
    result_shape: str = ""


class ComponentServicesProvider(Protocol):
    """组件服务声明来源（§6.3：``services.json`` 契约文件随组件发布）。

    宿主侧典型实现从锁文件 / 清单目录读取已部署组件的 ``ServicesDescriptor``；
    本层只消费 ``provides`` 声明（方法名 + returns_schema），不做完整 JSON Schema 验证。
    结构等价于 ``Callable[[str, str], ServicesDescriptor | None]``——接受二元函数，
    也接受带 ``lookup(component_id, component_version)`` 方法的对象。
    """

    def lookup(self, component_id: str, component_version: str) -> ServicesDescriptor | None: ...


ServicesLookup = Callable[[str, str], ServicesDescriptor | None]
"""服务声明查询：(component_id, component_version) → ServicesDescriptor | None。"""

ApprovalLookup = Callable[[ServiceCallContext, str, str], Iterable[str]]
"""已批准权限查询：(ctx, service, method) → 已批准到该部署+组件+方法的权限串集合。

§6.3「权限和归属」：宿主把批准结果落实到绑定的方法；本层不做权限扩大，
返回值直接作为 ``PluginBus.call(approved=...)`` 的输入（默认空 = 最低权限）。
"""

ScopeGuard = Callable[[ServiceCallContext], bool]
"""会话范围守卫：ctx 是否落在该部署允许的会话范围内（默认不注入 = 允许）。"""

BindingLookup = Callable[[str], Iterable[dict]]
"""部署绑定查询：deployment_id → 绑定行（alias/service/provider/consumer/major）。"""


def describe_structure(value: Any) -> str:
    """返回值的**结构摘要**（隐私安全：只描述形状，绝不含内容）。

    dict → ``object{a,b}``（键名排序）；list → ``array[3]``；其余 → 类型名。
    """
    if isinstance(value, dict):
        return "object{" + ",".join(sorted(str(k) for k in value)) + "}"
    if isinstance(value, list):
        return f"array[{len(value)}]"
    if value is None:
        return "null"
    return type(value).__name__


def schema_matches(schema: Any, result: Any) -> bool:
    """宽松结构比对（§6.3「最后校验返回值」）：声明的**顶层键必须存在**，嵌套不深校。

    - ``required`` 为非空列表时，result 必须是 dict 且含全部声明键；
    - ``type`` 为 ``object``/``array`` 时只核对大类；
    - 无 ``required`` 且无受识别 ``type`` 时视为通过（声明缺省不挡路）。
    """
    if not isinstance(schema, dict):
        return True
    required = schema.get("required")
    if isinstance(required, (list, tuple)) and required:
        if not isinstance(result, dict):
            return False
        return all(str(key) in result for key in required)
    stype = schema.get("type")
    if stype == "object" and not isinstance(result, dict):
        return False
    if stype == "array" and not isinstance(result, list):
        return False
    return True


class AppServices:
    """``services.call`` 编排层：组合 PluginBus + 部署绑定查询，自身不持有发送能力。

    调用链五步（每一步都是裁决点，失败即结构化返回，不抛异常）：

    1. **解析**：``engine.load_active(ctx.app_id)`` 取当前活动部署 → 比对 ctx 的
       deployment_id/revision（不一致 → ``STALE_REVISION``，§6.4 第 3 条）→
       核对会话范围（``scope_guard``，默认允许；受限 → ``SCOPE_NOT_ALLOWED``）→
       按绑定表 ``(alias, consumer==caller_component)`` 查 ResolvedBinding
       （查不到 → ``BINDING_NOT_FOUND``）。
    2. **请求校验**：params 必须是 dict（→ ``INVALID_PARAMS``）；method 必须在该
       服务 provides.methods 内有同名声明（→ ``METHOD_NOT_DECLARED``）。
    3. **总线调用**：``bus.call(caller_component, make_request(...), approved=...)``——
       鉴权、定向调用、trace 记录、超时/取消/环路保护都由总线承担；
       ``approved`` 来自 ``approval_lookup``（默认空 = 最低权限 → PERMISSION_DENIED）。
    4. **返回值校验**：总线响应 ok 时，若服务声明了 ``returns_schema`` 且实际结构
       不符（宽松比对）→ ``RESULT_SCHEMA_MISMATCH``，记录结构摘要（不含 params）。
    5. **范围核对审计**：调用入口的会话范围核对结果写入 ``last_scope_check`` 与
       ``ServiceCallResult.scope_checked``，供阶段六联调与出站层串联。

    统计：``snapshot()`` 给验收报告提供**真实数字**（calls/ok/error/by_code/latency）。
    """

    def __init__(self, bus: PluginBus, engine: DeploymentEngine, *,
                 services_lookup: ComponentServicesProvider | ServicesLookup | None = None,
                 approval_lookup: ApprovalLookup | None = None,
                 scope_guard: ScopeGuard | None = None,
                 binding_lookup: BindingLookup | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._bus = bus
        self._engine = engine
        self._lookup = _as_services_lookup(services_lookup)
        self._approval_lookup = approval_lookup
        self._scope_guard = scope_guard
        self._binding_lookup = binding_lookup or _engine_binding_lookup(engine)
        self._clock = clock
        self.last_scope_check: dict[str, Any] | None = None
        self._stats: dict[str, Any] = {
            "calls": 0, "ok": 0, "error": 0, "by_code": {}, "latency_ms_total": 0.0,
        }

    # ==================== 统计（验收报告的真实数字） ====================
    def snapshot(self) -> dict[str, Any]:
        """累计统计：calls / ok / error / by_code / latency_ms_total / latency_ms_avg。"""
        out = dict(self._stats)
        out["by_code"] = dict(self._stats["by_code"])
        calls = int(self._stats["calls"])
        out["latency_ms_avg"] = round(self._stats["latency_ms_total"] / calls, 3) if calls else 0.0
        return out

    def _bump(self, key: str) -> None:
        self._stats[key] = int(self._stats.get(key, 0)) + 1

    def _bump_code(self, code: str) -> None:
        table = self._stats["by_code"]
        table[code] = int(table.get(code, 0)) + 1

    # ==================== 会话范围核对（§6.3 跨插件调用核对点） ====================
    def scope_allowed(self, ctx: ServiceCallContext) -> bool:
        """调用入口的会话范围核对：默认允许（未注入守卫），受限即拒绝。

        结果同步写入 ``self.last_scope_check``（审计字段，含复合会话键与裁决原因，
        **不含** params / 返回内容），供阶段六联调与出站层串联。
        """
        if self._scope_guard is None:
            self._last_scope(ctx, True, "default allow (no scope_guard injected)")
            return True
        allowed = bool(self._scope_guard(ctx))
        self._last_scope(ctx, allowed, "scope_guard" if allowed else "scope_guard denied")
        return allowed

    def _last_scope(self, ctx: ServiceCallContext, allowed: bool, reason: str) -> None:
        self.last_scope_check = {
            "at": time.time(),
            "app_id": ctx.app_id,
            "deployment_id": ctx.deployment_id,
            "revision": ctx.revision,
            "caller_component": ctx.caller_component,
            "session_composite": ctx.session_scope.composite(),
            "allowed": allowed,
            "reason": reason,
        }

    # ==================== 主调用链（≤80 行） ====================
    async def call(self, alias: str, method: str, params: dict, *,
                   ctx: ServiceCallContext, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> ServiceCallResult:
        """``services.call(alias, method, params)``（§6.3「绑定和调用」）。"""
        started = self._clock()
        self._bump("calls")
        trace_id = ""
        binding: ResolvedBinding | None = None

        def done(ok: bool, code: str, **kw: Any) -> ServiceCallResult:
            self._bump("ok" if ok else "error")
            self._bump_code(code)
            duration = round((self._clock() - started) * 1000.0, 3)
            self._stats["latency_ms_total"] += duration
            return ServiceCallResult(
                ok=ok, code=code, result=kw.get("result"), error_message=kw.get("error_message", ""),
                trace_id=kw.get("trace_id") or trace_id, resolved_binding=kw.get("resolved_binding"),
                scope_checked=bool(kw.get("scope_checked")), duration_ms=duration,
                result_shape=kw.get("result_shape", ""))

        # 1) 解析：活动修订一致性（§6.4 第 3 条）→ 会话范围（§6.3 跨插件调用核对点）→ alias 绑定
        active = self._engine.load_active(ctx.app_id)
        if active is None:
            return done(False, CODE_NO_ACTIVE_DEPLOYMENT,
                        error_message=f"应用 {ctx.app_id} 没有活动部署")
        if active.deployment_id != ctx.deployment_id or active.revision != ctx.revision:
            return done(False, CODE_STALE_REVISION,
                        error_message=f"调用方修订 r{ctx.revision}/{ctx.deployment_id} "
                                      f"与当前活动修订 r{active.revision}/{active.deployment_id} 不一致")
        if not self.scope_allowed(ctx):
            return done(False, CODE_SCOPE_NOT_ALLOWED,
                        error_message="会话范围不在该部署允许范围内（跨插件调用核对点）")
        binding = self._resolve_alias(active, ctx.caller_component, alias)
        if binding is None:
            return done(False, CODE_BINDING_NOT_FOUND,
                        error_message=f"别名 {alias!r} 未在部署 {active.deployment_id} "
                                      f"为组件 {ctx.caller_component!r} 绑定")
        # 2) 请求校验：params 类型 + 方法声明（§6.3 services.json）
        if not isinstance(params, dict):
            return done(False, CODE_INVALID_PARAMS,
                        error_message=f"params 必须是 dict（实际类型: {type(params).__name__}）")
        decl = self._declared_method(binding, method)
        if decl is None:
            return done(False, CODE_METHOD_NOT_DECLARED,
                        error_message=f"方法 {method!r} 未在 {binding.service}@{binding.major} "
                                      f"的 provides.methods 内声明（提供方 {binding.provider}）")
        # 3) 总线调用：鉴权 / 定向调用 / trace 由 PluginBus 承担（approved 不做权限扩大）
        request = make_request(binding.provider, method, params,
                               source=ctx.caller_component, timeout_ms=timeout_ms)
        trace_id = str(request.get("trace_id") or "")
        approved = self._approved_for(ctx, binding.service, method)
        response = await self._bus.call(ctx.caller_component, request, approved=approved)
        trace_id = str((response or {}).get("trace_id") or trace_id)
        # 4) 返回值校验：总线响应模型（ok/error/result）+ 宽松结构比对
        if not isinstance(response, dict) or not response.get("ok"):
            err = (response or {}).get("error") if isinstance(response, dict) else None
            err = err if isinstance(err, dict) else {}
            code = str(err.get("code") or CODE_BUS_ERROR)
            return done(False, code, error_message=str(err.get("message") or code),
                        resolved_binding=binding, scope_checked=True)
        result = response.get("result")
        shape = describe_structure(result)
        returns_schema = getattr(decl, "returns_schema", None)
        if returns_schema is not None and not schema_matches(returns_schema, result):
            required = returns_schema.get("required") if isinstance(returns_schema, dict) else None
            return done(False, CODE_RESULT_SCHEMA_MISMATCH,
                        error_message=f"返回值结构与 {binding.service}.{method} 声明不符："
                                      f"声明要求顶层键 {sorted(map(str, required or []))}，"
                                      f"实际结构 {shape}（仅结构摘要，不含内容）",
                        resolved_binding=binding, scope_checked=True,
                        trace_id=trace_id, result_shape=shape)
        return done(True, CODE_OK, result=result, resolved_binding=binding,
                    scope_checked=True, trace_id=trace_id, result_shape=shape)

    # ==================== 解析与校验助手 ====================
    def _resolve_alias(self, active: Any, caller_component: str, alias: str) -> ResolvedBinding | None:
        """从活动部署的绑定表查 (alias, consumer==caller_component) → ResolvedBinding。

        消费方不匹配同样视为未绑定（§6.3「权限和归属」：渲染器只拿到编辑插件实际传入
        的稿件——alias 归属于发起调用的消费方，别的组件的别名不可借用）。
        """
        for row in self._binding_lookup(active.deployment_id):
            if str(row.get("alias", "")) != alias or str(row.get("consumer_component", "")) != caller_component:
                continue
            consumer = str(row.get("consumer_component", ""))
            provider = str(row.get("provider_component", ""))
            versions = getattr(active, "component_versions", {}) or {}
            return ResolvedBinding(
                consumer=consumer, alias=alias, service=str(row.get("service", "")),
                major=int(row.get("major", 1) or 1), provider=provider,
                consumer_version=str(versions.get(consumer, "")),
                provider_version=str(versions.get(provider, "")),
            )
        return None

    def _declared_method(self, binding: ResolvedBinding, method: str) -> Any:
        """在 provide 方组件的 services.json 声明里查方法（duck-typing，返回 ServiceMethod-ish）。"""
        if self._lookup is None:
            return None
        desc = self._lookup(binding.provider, binding.provider_version)
        if desc is None:
            return None
        for iface in getattr(desc, "provides", ()) or ():
            if str(getattr(iface, "service", "")) != binding.service:
                continue
            if int(getattr(iface, "major", 0) or 0) != binding.major:
                continue
            for m in getattr(iface, "methods", ()) or ():
                if str(getattr(m, "name", "")) == method:
                    return m
        return None

    def _approved_for(self, ctx: ServiceCallContext, service: str, method: str) -> Iterable[str]:
        """已批准集合（§6.3：批准结果落实到绑定的方法；默认空 = 最低权限）。"""
        if self._approval_lookup is None:
            return ()
        return self._approval_lookup(ctx, service, method)


def _as_services_lookup(provider: ComponentServicesProvider | ServicesLookup | None) -> ServicesLookup | None:
    """归一化服务声明来源：带 ``lookup`` 方法的对象或二元函数都接受。"""
    if provider is None:
        return None
    lookup = getattr(provider, "lookup", None)
    if callable(lookup):
        return lookup
    if callable(provider):
        return provider
    raise TypeError(f"services_lookup 必须是二元函数或带 lookup 方法的对象（实际类型: "
                    f"{type(provider).__name__}）")


def _engine_binding_lookup(engine: DeploymentEngine) -> BindingLookup:
    """默认绑定查询：从部署引擎的存储读该部署的绑定行（只读）。"""
    store = getattr(engine, "store", None)
    list_bindings = getattr(store, "list_bindings", None)
    if not callable(list_bindings):
        raise TypeError("engine 缺少 store.list_bindings（绑定查询入口），请注入 binding_lookup")
    return list_bindings
