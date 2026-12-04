"""tests/test_app_services.py —— ``services.call`` 别名解析调用链（§6.3「绑定和调用」）。

覆盖五步裁决点：解析（活动修订 + 会话范围 + alias 绑定）→ 请求校验 → PluginBus →
返回值校验 → 范围核对审计。全部内存内桩（mock bus + 注入服务声明 + 真实
Deployment/AppSpec 数据类），无真机、无网络、无 sqlite。

夹具说明：本文件自带的桩目录不落盘（`tests/fixtures/` 是协议语料目录，新 fixture
应放 `tests/app_fixtures/`；本测试全部内联构造，无需新增磁盘 fixture）。
"""
import pytest

from src.plugins.app_deploy_state import Deployment
from src.plugins.app_services import (
    CODE_BINDING_NOT_FOUND,
    CODE_BUS_ERROR,
    CODE_INVALID_PARAMS,
    CODE_METHOD_NOT_DECLARED,
    CODE_NO_ACTIVE_DEPLOYMENT,
    CODE_OK,
    CODE_RESULT_SCHEMA_MISMATCH,
    CODE_SCOPE_NOT_ALLOWED,
    CODE_STALE_REVISION,
    AppServices,
    ServiceCallContext,
    SessionScope,
    describe_structure,
    schema_matches,
)
from src.plugins.app_spec import ResolvedBinding, parse_services_descriptor

SERVICE = "flowerie.journal.layout"

LAYOUT_DESC = parse_services_descriptor({
    "provides": [{
        "service": SERVICE, "major": 1,
        "methods": [
            {"name": "render",
             "params_schema": {"type": "object",
                               "properties": {"title": {"type": "string"},
                                              "items": {"type": "array"}},
                               "required": ["title", "items"]},
             "returns_schema": {"type": "object",
                                "properties": {"lines": {"type": "array"}},
                                "required": ["lines"]}},
            {"name": "ping", "returns_schema": None},
        ],
    }],
})

GO_DESC = parse_services_descriptor({
    "provides": [{
        "service": SERVICE, "major": 1,
        "methods": [{"name": "render",
                     "returns_schema": {"type": "object", "required": ["blocks"]}}],
    }],
})


# ---------- 桩 ----------
class StubBus:
    """PluginBus 桩：记录每次调用，按预设队列返回响应模型 dict。"""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    async def call(self, caller_id, request, *, approved=()):
        self.calls.append({"caller_id": caller_id, "request": dict(request),
                           "approved": frozenset(approved)})
        if self.responses:
            return self.responses.pop(0)
        return {"request_id": request.get("request_id"), "ok": True, "result": {"lines": ["一期"]}}


class StubStore:
    def __init__(self, bindings):
        self._bindings = bindings

    def list_bindings(self, deployment_id):
        return list(self._bindings.get(deployment_id, []))


class StubEngine:
    """DeploymentEngine 桩：只实现 load_active + store.list_bindings（组合契约）。"""

    def __init__(self, active=None, bindings=None):
        self._active = dict(active or {})
        self.store = StubStore(bindings or {})

    def load_active(self, app_id):
        return self._active.get(app_id)

    def set_active(self, dep):
        self._active[dep.app_id] = dep


def make_deployment(app_id="group_journal", deployment_id="deploy_aaaaaaaa", revision=1,
                    versions=None, bindings=None, engine=None):
    versions = versions or {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
    dep = Deployment(deployment_id=deployment_id, app_id=app_id, revision=revision,
                     status="active", component_versions=versions)
    rows = bindings if bindings is not None else [
        {"alias": "layout", "service": SERVICE, "provider_component": "layout_ts",
         "consumer_component": "editor_py", "major": 1}]
    engine = engine or StubEngine(active={app_id: dep}, bindings={deployment_id: rows})
    return dep, engine


def make_ctx(**kw):
    base = {"caller_component": "editor_py", "app_id": "group_journal",
            "deployment_id": "deploy_aaaaaaaa", "revision": 1}
    base.update(kw)
    return ServiceCallContext(**base)


def make_ctx_scoped(platform="qq", account="acc_1", ctype="group", ext="9876543210"):
    return ServiceCallContext(
        caller_component="editor_py", app_id="group_journal",
        deployment_id="deploy_aaaaaaaa", revision=1,
        session_scope=SessionScope(platform_id=platform, account_id=account,
                                   conversation_type=ctype, external_id=ext))


DRAFT = {"title": "猫猫专刊", "items": ["猫猫很可爱", "猫猫会踩奶"]}


def ok_response(result=None):
    return {"request_id": "req_1", "ok": True, "result": {"lines": ["一期"]} if result is None else result}


def err_response(code, message=""):
    return {"request_id": "req_1", "ok": False, "error": {"code": code, "message": message, "data": {}}}


# ---------- 1) 解析：别名解析成功 ----------
async def test_alias_resolution_success():
    dep, engine = make_deployment()
    bus = StubBus()
    svc = AppServices(bus, engine,
                      services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.code == CODE_OK
    assert res.result == {"lines": ["一期"]}
    assert isinstance(res.resolved_binding, ResolvedBinding)
    assert res.resolved_binding.provider == "layout_ts"
    assert res.resolved_binding.provider_version == "1.3.2"
    assert res.resolved_binding.consumer_version == "1.0.0"
    assert res.resolved_binding.service == SERVICE and res.resolved_binding.major == 1
    assert res.scope_checked is True
    assert res.duration_ms >= 0.0


async def test_bus_receives_resolved_target_and_trace():
    dep, engine = make_deployment()
    bus = StubBus()
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    await svc.call("layout", "render", DRAFT, ctx=make_ctx(), timeout_ms=2500)
    assert len(bus.calls) == 1
    call = bus.calls[0]
    assert call["caller_id"] == "editor_py"
    req = call["request"]
    assert req["target"]["plugin_id"] == "layout_ts"
    assert req["target"].get("instance_id", "") == ""
    assert req["method"] == "render"
    assert req["params"] == DRAFT
    assert req["source"] == {"plugin_id": "editor_py", "runtime": ""}
    assert req["timeout"] == 2500
    assert req["trace_id"]


async def test_services_lookup_object_with_lookup_method():
    """ComponentServicesProvider Protocol 形式（带 lookup 方法的对象）。"""
    class Provider:
        def lookup(self, component_id, component_version):
            assert component_id == "layout_ts" and component_version == "1.3.2"
            return LAYOUT_DESC

    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=Provider())
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok


async def test_binding_not_found_unknown_alias():
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("typeset", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_BINDING_NOT_FOUND
    assert res.resolved_binding is None
    assert "typeset" in res.error_message


async def test_binding_not_found_alias_of_other_consumer():
    """alias 归属于发起调用的消费方：别的组件的别名不可借用（渲染器只拿到实际传入的稿件）。"""
    rows = [{"alias": "layout", "service": SERVICE, "provider_component": "layout_ts",
             "consumer_component": "other_py", "major": 1}]
    dep = Deployment(deployment_id="deploy_bbbbbbbb", app_id="group_journal", revision=1,
                     status="active", component_versions={"editor_py": "1.0.0", "layout_ts": "1.3.2"})
    engine = StubEngine(active={"group_journal": dep}, bindings={dep.deployment_id: rows})
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx(deployment_id=dep.deployment_id))
    assert not res.ok and res.code == CODE_BINDING_NOT_FOUND


# ---------- STALE_REVISION（旧实例迟到调用，§6.4 第 3 条） ----------
async def test_stale_revision_lower_revision():
    """旧修订实例迟到调用：活动修订已前进到 r2，调用方仍持 r1 → 拒绝。"""
    dep, engine = make_deployment(revision=2, deployment_id="deploy_cccccccc")
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    ctx = ServiceCallContext(caller_component="editor_py", app_id="group_journal",
                             deployment_id="deploy_cccccccc", revision=1)
    res = await svc.call("layout", "render", DRAFT, ctx=ctx)
    assert not res.ok and res.code == CODE_STALE_REVISION
    assert "r2" in res.error_message and "r1" in res.error_message


async def test_stale_revision_other_deployment_id():
    """同应用切到新部署（deployment_id 变更）：旧部署的调用被拒绝。"""
    dep, engine = make_deployment(revision=1, deployment_id="deploy_newone1")
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    ctx = make_ctx(deployment_id="deploy_oldone1")
    res = await svc.call("layout", "render", DRAFT, ctx=ctx)
    assert not res.ok and res.code == CODE_STALE_REVISION


async def test_no_active_deployment():
    engine = StubEngine()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_NO_ACTIVE_DEPLOYMENT


# ---------- 2) 请求校验 ----------
async def test_method_not_declared():
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "renderx", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_METHOD_NOT_DECLARED
    assert "renderx" in res.error_message and SERVICE in res.error_message


async def test_method_not_declared_major_mismatch():
    """绑定 major=1 但提供方只声明 major=2：声明不匹配 = 未声明。"""
    desc = parse_services_descriptor({"provides": [
        {"service": SERVICE, "major": 2, "methods": [{"name": "render"}]}]})
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: desc)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_METHOD_NOT_DECLARED


async def test_method_not_declared_without_services_lookup():
    """未注入服务声明：无法核对声明 = 拒绝（不静默放行）。"""
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_METHOD_NOT_DECLARED


async def test_invalid_params_not_dict():
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", [("title", "x")], ctx=make_ctx())
    assert not res.ok and res.code == CODE_INVALID_PARAMS
    assert "list" in res.error_message


# ---------- 3) 总线：鉴权 / 透传 ----------
async def test_permission_denied_passthrough_empty_approved():
    """approved 默认空 = 最低权限：总线 PERMISSION_DENIED 原样透传。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[err_response("PERMISSION_DENIED", "未批准调用 layout_ts.render")])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == "PERMISSION_DENIED"
    assert "未批准调用" in res.error_message
    assert bus.calls[0]["approved"] == frozenset()


async def test_approved_lookupfeeds_bus():
    """approval_lookup 返回的已批准集合原样进入 bus.call(approved=...)，不做权限扩大。"""
    dep, engine = make_deployment()
    bus = StubBus()
    seen = []

    def approval(ctx, service, method):
        seen.append((ctx.deployment_id, service, method))
        return ["plugin.call.layout_ts.render"]

    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      approval_lookup=approval)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.code == CODE_OK
    assert bus.calls[0]["approved"] == frozenset({"plugin.call.layout_ts.render"})
    assert seen == [("deploy_aaaaaaaa", SERVICE, "render")]


async def test_timeout_passthrough():
    dep, engine = make_deployment()
    bus = StubBus(responses=[err_response("TIMEOUT", "等待 layout_ts.render 回执超时")])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx(), timeout_ms=500)
    assert not res.ok and res.code == "TIMEOUT"
    assert "超时" in res.error_message


async def test_bus_response_without_error_payload():
    """总线响应缺 error 三件套：兜底 BUS_ERROR 而不崩。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[{"request_id": "req_1", "ok": False}])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_BUS_ERROR


# ---------- 4) 返回值校验 ----------
async def test_result_schema_mismatch():
    """服务声明 required=[lines]，总线返回缺 lines → RESULT_SCHEMA_MISMATCH。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[ok_response({"columns": ["a", "b"]})])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_RESULT_SCHEMA_MISMATCH
    assert res.result_shape == "object{columns}"
    assert "lines" in res.error_message
    assert "object{columns}" in res.error_message


async def test_result_schema_mismatch_does_not_leak_params():
    """错误消息只含结构摘要：草稿内容（稿件文本）不得进入 error_message。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[ok_response({"columns": ["x"]})])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert not res.ok and res.code == CODE_RESULT_SCHEMA_MISMATCH
    for secret in ("猫猫专刊", "猫猫很可爱", "猫猫会踩奶"):
        assert secret not in res.error_message
        assert secret not in res.result_shape
    assert res.resolved_binding is not None  # 仍携带解析结果供排错


async def test_result_schema_pass_with_extra_keys():
    """声明顶层键存在即通过：额外键与嵌套结构不深校。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[ok_response({"lines": ["a"], "meta": {"n": 1}})])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.code == CODE_OK
    assert res.result_shape == "object{lines,meta}"


async def test_result_schema_pass_without_returns_schema():
    """方法未声明 returns_schema（None）→ 不做结构校验，直接放行。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[ok_response("plain text")])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "ping", {}, ctx=make_ctx())
    assert res.ok and res.result == "plain text"
    assert res.result_shape == "str"


# ---------- 5) 会话范围核对 + 审计 ----------
async def test_scope_denied_blocks_bus():
    """scope_guard 拒绝 → SCOPE_NOT_ALLOWED，且总线根本不被调用。"""
    dep, engine = make_deployment()
    bus = StubBus()

    def guard(ctx):
        return ctx.session_scope.external_id == "allowed_group"

    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      scope_guard=guard)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx_scoped(ext="999"))
    assert not res.ok and res.code == CODE_SCOPE_NOT_ALLOWED
    assert res.scope_checked is False
    assert bus.calls == []


async def test_scope_allowed_proceeds_and_audit():
    dep, engine = make_deployment()
    bus = StubBus()
    audit = []

    def guard(ctx):
        audit.append(ctx.session_scope.composite())
        return True

    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      scope_guard=guard)
    ctx = make_ctx_scoped()
    res = await svc.call("layout", "render", DRAFT, ctx=ctx)
    assert res.ok and res.scope_checked is True
    assert audit == ["qq|acc_1|group|9876543210|"]
    assert svc.last_scope_check == {
        "at": svc.last_scope_check["at"],
        "app_id": "group_journal",
        "deployment_id": "deploy_aaaaaaaa",
        "revision": 1,
        "caller_component": "editor_py",
        "session_composite": "qq|acc_1|group|9876543210|",
        "allowed": True,
        "reason": "scope_guard",
    }


async def test_scope_default_allow_without_guard():
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx_scoped())
    assert res.ok and res.scope_checked is True
    assert svc.last_scope_check is not None
    assert svc.last_scope_check["allowed"] is True
    assert "default allow" in svc.last_scope_check["reason"]


async def test_scope_denied_audit_recorded():
    """被拒绝的范围核对也写入审计字段（出站层与阶段六联调可串联）。"""
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      scope_guard=lambda ctx: False)
    await svc.call("layout", "render", DRAFT, ctx=make_ctx_scoped(ext="bad"))
    assert svc.last_scope_check["allowed"] is False
    assert "|bad|" in svc.last_scope_check["session_composite"]


# ---------- trace 透传 ----------
async def test_trace_id_passthrough_generated():
    dep, engine = make_deployment()
    bus = StubBus()
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.trace_id and res.trace_id == bus.calls[0]["request"]["trace_id"]


async def test_trace_id_passthrough_echoed_by_bus():
    """总线响应自带 trace_id 时以总线为准（跨插件 trace 传播）。"""
    dep, engine = make_deployment()
    bus = StubBus(responses=[{"request_id": "req_1", "ok": True, "result": {"lines": []},
                             "trace_id": "trace_from_bus"}])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.trace_id == "trace_from_bus"


# ---------- 统计 ----------
async def test_snapshot_counts():
    dep, engine = make_deployment()
    bus = StubBus(responses=[
        ok_response({"lines": ["a"]}),
        err_response("PERMISSION_DENIED"),
        err_response("TIMEOUT"),
    ])
    svc = AppServices(bus, engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    ctx = make_ctx()
    await svc.call("layout", "render", DRAFT, ctx=ctx)
    await svc.call("layout", "render", DRAFT, ctx=ctx)
    await svc.call("layout", "render", DRAFT, ctx=ctx)
    snap = svc.snapshot()
    assert snap["calls"] == 3 and snap["ok"] == 1 and snap["error"] == 2
    assert snap["by_code"] == {"OK": 1, "PERMISSION_DENIED": 1, "TIMEOUT": 1}
    assert snap["latency_ms_total"] >= 0.0
    assert 0.0 <= snap["latency_ms_avg"] <= max(snap["latency_ms_total"], 0.001) + 0.001


async def test_snapshot_error_path_counts_by_code():
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    await svc.call("nope", "render", DRAFT, ctx=make_ctx())
    await svc.call("layout", "render", "not-a-dict", ctx=make_ctx())
    snap = svc.snapshot()
    assert snap["calls"] == 2 and snap["ok"] == 0 and snap["error"] == 2
    assert snap["by_code"]["BINDING_NOT_FOUND"] == 1
    assert snap["by_code"]["INVALID_PARAMS"] == 1


# ---------- 跨部署隔离 ----------
async def test_same_alias_isolated_across_deployments():
    """同一别名 "layout" 在两个应用部署里指向不同 provider（TS vs Go），互不串。"""
    dep_a = Deployment(deployment_id="deploy_journal", app_id="group_journal", revision=1,
                       status="active",
                       component_versions={"editor_py": "1.0.0", "layout_ts": "1.3.2"})
    dep_b = Deployment(deployment_id="deploy_journalx", app_id="group_journal_x", revision=1,
                       status="active",
                       component_versions={"editor_py": "1.0.0", "layout_go": "0.9.0"})
    engine = StubEngine(
        active={"group_journal": dep_a, "group_journal_x": dep_b},
        bindings={
            "deploy_journal": [{"alias": "layout", "service": SERVICE,
                                "provider_component": "layout_ts",
                                "consumer_component": "editor_py", "major": 1}],
            "deploy_journalx": [{"alias": "layout", "service": SERVICE,
                                 "provider_component": "layout_go",
                                 "consumer_component": "editor_py", "major": 1}],
        })

    def lookup(cid, ver):
        return {"layout_ts": LAYOUT_DESC, "layout_go": GO_DESC}.get(cid)

    bus = StubBus(responses=[ok_response({"lines": ["ts"]}), ok_response({"blocks": [1]})])
    svc = AppServices(bus, engine, services_lookup=lookup)
    res_a = await svc.call("layout", "render", DRAFT, ctx=make_ctx(
        app_id="group_journal", deployment_id="deploy_journal"))
    res_b = await svc.call("layout", "render", DRAFT, ctx=make_ctx(
        app_id="group_journal_x", deployment_id="deploy_journalx"))
    assert res_a.ok and res_a.resolved_binding.provider == "layout_ts"
    assert res_a.resolved_binding.provider_version == "1.3.2"
    assert res_a.result == {"lines": ["ts"]}
    assert res_b.ok and res_b.resolved_binding.provider == "layout_go"
    assert res_b.resolved_binding.provider_version == "0.9.0"
    assert res_b.result == {"blocks": [1]}
    targets = [c["request"]["target"]["plugin_id"] for c in bus.calls]
    assert targets == ["layout_ts", "layout_go"]


async def test_cross_deployment_ctx_mismatch_rejected():
    """B 部署的上下文拿不到 A 部署的绑定（deployment_id 不匹配即 STALE_REVISION）。"""
    dep_a, engine_a = make_deployment(app_id="group_journal", deployment_id="deploy_journal")
    engine = StubEngine()
    engine.set_active(dep_a)
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx(
        app_id="group_journal", deployment_id="deploy_journalx"))
    assert not res.ok and res.code == CODE_STALE_REVISION


# ---------- 结构摘要 / 宽松比对工具 ----------
def test_describe_structure_shapes():
    assert describe_structure({"b": 1, "a": 2}) == "object{a,b}"
    assert describe_structure([1, 2, 3]) == "array[3]"
    assert describe_structure(None) == "null"
    assert describe_structure("txt") == "str"
    assert describe_structure(7) == "int"


def test_schema_matches_loose_rules():
    schema = {"type": "object", "required": ["lines"]}
    assert schema_matches(schema, {"lines": []})
    assert schema_matches(schema, {"lines": [], "extra": 1})
    assert not schema_matches(schema, {"columns": []})
    assert not schema_matches(schema, ["lines"])
    assert schema_matches(None, {"anything": 1})
    assert not schema_matches({"type": "array"}, "nope")
    assert schema_matches({"type": "object"}, {"lines": []})


def test_invalid_services_lookup_type_rejected():
    dep, engine = make_deployment()
    with pytest.raises(TypeError, match="services_lookup"):
        AppServices(StubBus(), engine, services_lookup=object())


def test_engine_without_binding_lookup_rejected():
    class BareEngine:
        def load_active(self, app_id):
            return None

    with pytest.raises(TypeError, match="binding_lookup"):
        AppServices(StubBus(), BareEngine())


async def test_injected_binding_lookup_overrides_engine():
    rows = [{"alias": "layout", "service": SERVICE, "provider_component": "layout_ts",
             "consumer_component": "editor_py", "major": 1}]
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      binding_lookup=lambda deployment_id: rows if deployment_id == dep.deployment_id else [])
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.code == CODE_OK


async def test_clock_injected_for_duration():
    ticks = iter([1000.0, 1000.05])
    dep, engine = make_deployment()
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      clock=lambda: next(ticks))
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx())
    assert res.ok and res.duration_ms == pytest.approx(50.0, abs=0.001)


async def test_scope_check_runs_after_revision_gate():
    """修订已旧时，范围守卫不应被触发（STALE_REVISION 优先，且审计未发生）。"""
    dep, engine = make_deployment(revision=5, deployment_id="deploy_newnew")
    seen = []
    svc = AppServices(StubBus(), engine, services_lookup=lambda cid, ver: LAYOUT_DESC,
                      scope_guard=lambda ctx: seen.append(ctx) or True)
    res = await svc.call("layout", "render", DRAFT, ctx=make_ctx(deployment_id="deploy_newnew",
                                                                 revision=4))
    assert res.code == CODE_STALE_REVISION
    assert seen == []
    assert svc.last_scope_check is None


def test_session_scope_composite():
    scope = SessionScope(platform_id="wechat", account_id="acc_2", conversation_type="group",
                         external_id="00leading", scope_extra="t1")
    assert scope.composite() == "wechat|acc_2|group|00leading|t1"
    assert SessionScope().composite() == "||||"
