"""`src/plugins/app_spec.py` 解析层测试（§6.3「包、接口和锁文件」，阶段五地基）。

覆盖：合法解析（含 §6.3 群刊示例 JSON 原样喂入与磁盘 fixture）、每条校验规则的非法样本、
摘要确定性、resolve_bindings 的五种冲突（missing_service / ambiguous_binding /
major_mismatch / cycle / 自环）与合法多组件解析。

证据等级：[CODE]（纯函数单元测试，无真机、无网络）。
"""
import dataclasses
import json
from pathlib import Path

import pytest

from src.plugins.app_spec import (
    APP_MANIFEST_FORMAT,
    KIND_AMBIGUOUS_BINDING,
    KIND_CYCLE,
    KIND_MAJOR_MISMATCH,
    KIND_MISSING_SERVICE,
    AppBinding,
    AppManifest,
    AppSpecError,
    ConflictError,
    ResolveResult,
    ServicesDescriptor,
    app_manifest_digest,
    contract_digest,
    parse_app_manifest,
    parse_services_descriptor,
    resolve_bindings,
)

FIXTURE_DIR = Path(__file__).parent / "app_fixtures" / "group_journal"
SERVICE = "flowerie.journal.layout"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _spec_manifest() -> dict:
    """§6.3 群刊应用清单示例（原样）。"""
    return {
        "format": 1,
        "id": "group_journal",
        "version": "1.0.0",
        "entry_component": "editor_py",
        "components": {"editor_py": "1.0.0", "layout_ts": "1.3.2"},
        "bindings": [
            {"consumer": "editor_py", "alias": "layout", "service": SERVICE,
             "major": 1, "provider": "layout_ts"},
        ],
    }


def _manifest(data: dict | None = None, **overrides) -> AppManifest:
    base = _spec_manifest() if data is None else dict(data)
    base.update(overrides)
    return parse_app_manifest(base)


def _interface(service: str = SERVICE, major: int = 1,
               methods: tuple[str, ...] = ("render",)) -> dict:
    return {
        "service": service,
        "major": major,
        "methods": [
            {"name": name,
             "params_schema": {"type": "object", "properties": {"draft": {"type": "object"}}},
             "returns_schema": {"type": "object", "properties": {"lines": {"type": "array"}}}}
            for name in methods
        ],
    }


def _provides(service: str = SERVICE, major: int = 1,
              methods: tuple[str, ...] = ("render",)) -> ServicesDescriptor:
    return parse_services_descriptor({"provides": [_interface(service, major, methods)]})


def _requires(service: str = SERVICE, major: int = 1,
              methods: tuple[str, ...] = ("render",)) -> ServicesDescriptor:
    return parse_services_descriptor({"requires": [_interface(service, major, methods)]})


# --------------------------------------------------------------------------------------
# 应用清单解析（合法样本）
# --------------------------------------------------------------------------------------
def test_parse_group_journal_spec_example():
    """§6.3 示例 JSON 原样喂入，字段全部正确解析。[CODE]"""
    manifest = _manifest()
    assert manifest.format == 1
    assert manifest.id == "group_journal"
    assert manifest.version == "1.0.0"
    assert manifest.entry_component == "editor_py"
    assert manifest.components == {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
    assert manifest.bindings == (
        AppBinding(consumer="editor_py", alias="layout", service=SERVICE, major=1,
                   provider="layout_ts"),
    )
    assert manifest.extras == {}


def test_parse_manifest_from_fixture_file():
    """磁盘 fixture（后续 wave 的示例应用）解析一致。[CODE]"""
    manifest = parse_app_manifest(_load_json(FIXTURE_DIR / "flowerie.app.json"))
    assert manifest.id == "group_journal"
    assert manifest.entry_component == "editor_py"
    assert set(manifest.components) == {"editor_py", "layout_ts"}
    assert len(manifest.bindings) == 1


def test_parse_manifest_extras_preserved():
    """已知字段以外的顶层键（如将来的平台产物声明）原样保留。[CODE]"""
    data = _spec_manifest()
    data["platform_artifacts"] = {"linux_x64": {"editor_py": "dist/editor_py.zip"}}
    manifest = _manifest(data)
    assert manifest.extras == {"platform_artifacts": {"linux_x64": {"editor_py": "dist/editor_py.zip"}}}


def test_manifest_no_bindings_allowed():
    """bindings 必填但可为空（无服务依赖的单组件应用）。[CODE]"""
    manifest = _manifest(bindings=[])
    assert manifest.bindings == ()


# --------------------------------------------------------------------------------------
# 应用清单校验规则（每条一个非法样本）
# --------------------------------------------------------------------------------------
def test_format_must_be_one():
    with pytest.raises(AppSpecError) as exc:
        _manifest(format=2)
    assert exc.value.field == "format"
    assert "format=1" in exc.value.reason
    with pytest.raises(AppSpecError):
        _manifest(format="1")   # 字符串 1 同样拒绝


def test_missing_required_field_rejected():
    for key in ("format", "id", "version", "entry_component", "components", "bindings"):
        data = _spec_manifest()
        del data[key]
        with pytest.raises(AppSpecError) as exc:
            parse_app_manifest(data)
        assert "缺少必填字段" in exc.value.reason


def test_illegal_app_id():
    with pytest.raises(AppSpecError) as exc:
        _manifest(id="Group-Journal!")
    assert exc.value.field == "id"


def test_illegal_version():
    with pytest.raises(AppSpecError) as exc:
        _manifest(version="1.0")
    assert exc.value.field == "version"


def test_entry_component_not_in_components():
    with pytest.raises(AppSpecError) as exc:
        _manifest(entry_component="editor_go")
    assert exc.value.field == "entry_component"
    assert "不在 components 内" in exc.value.reason


def test_binding_consumer_not_in_components():
    data = _spec_manifest()
    data["bindings"][0]["consumer"] = "editor_go"
    with pytest.raises(AppSpecError) as exc:
        parse_app_manifest(data)
    assert exc.value.field == "bindings[0].consumer"


def test_binding_provider_not_in_components():
    data = _spec_manifest()
    data["bindings"][0]["provider"] = "layout_go"
    with pytest.raises(AppSpecError) as exc:
        parse_app_manifest(data)
    assert exc.value.field == "bindings[0].provider"


def test_alias_duplicate_within_consumer():
    data = _spec_manifest()
    data["bindings"].append(
        {"consumer": "editor_py", "alias": "layout", "service": "flowerie.journal.other",
         "major": 1, "provider": "layout_ts"})
    with pytest.raises(AppSpecError) as exc:
        parse_app_manifest(data)
    assert exc.value.field == "bindings[1].alias"
    assert "重复" in exc.value.reason


def test_service_name_must_be_dotted():
    for bad in ("journal_layout", "Flowerie.Journal.Layout", "flowerie.", ".journal.layout"):
        data = _spec_manifest()
        data["bindings"][0]["service"] = bad
        with pytest.raises(AppSpecError) as exc:
            parse_app_manifest(data)
        assert exc.value.field == "bindings[0].service", bad


def test_major_must_be_positive_int():
    for bad in (0, -1, "1", 1.0, True):
        data = _spec_manifest()
        data["bindings"][0]["major"] = bad
        with pytest.raises(AppSpecError) as exc:
            parse_app_manifest(data)
        assert exc.value.field == "bindings[0].major", bad


def test_manifest_must_be_json_object():
    with pytest.raises(AppSpecError):
        parse_app_manifest(["not", "a", "dict"])


def test_component_version_must_be_xyz():
    data = _spec_manifest()
    data["components"]["layout_ts"] = "1.3"
    with pytest.raises(AppSpecError) as exc:
        parse_app_manifest(data)
    assert exc.value.field == "components.layout_ts"


# --------------------------------------------------------------------------------------
# 服务契约解析
# --------------------------------------------------------------------------------------
def test_parse_services_descriptors_from_fixtures():
    """群刊两个组件的 services.json：editor_py requires / layout_ts provides 同接口。[CODE]"""
    editor = parse_services_descriptor(
        _load_json(FIXTURE_DIR / "components" / "editor_py" / "services.json"))
    layout = parse_services_descriptor(
        _load_json(FIXTURE_DIR / "components" / "layout_ts" / "services.json"))
    assert len(editor.provides) == 0 and len(editor.requires) == 1
    assert len(layout.provides) == 1 and len(layout.requires) == 0
    req, prov = editor.requires[0], layout.provides[0]
    assert (req.service, req.major) == (prov.service, prov.major) == (SERVICE, 1)
    assert [m.name for m in req.methods] == [m.name for m in prov.methods] == ["render"]
    assert req.methods[0].params_schema == prov.methods[0].params_schema
    assert req.methods[0].returns_schema["required"] == ["lines"]


def test_services_duplicate_method_name_rejected():
    iface = _interface(methods=("render", "render"))
    with pytest.raises(AppSpecError) as exc:
        parse_services_descriptor({"provides": [iface]})
    assert exc.value.field == "provides[0].methods[1].name"


def test_services_duplicate_interface_rejected():
    data = {"provides": [_interface(), _interface()]}
    with pytest.raises(AppSpecError) as exc:
        parse_services_descriptor(data)
    assert "重复声明" in exc.value.reason


def test_services_schema_must_be_dict():
    iface = _interface()
    iface["methods"][0]["params_schema"] = ["not", "a", "dict"]
    with pytest.raises(AppSpecError) as exc:
        parse_services_descriptor({"provides": [iface]})
    assert exc.value.field == "provides[0].methods[0].params_schema"


def test_services_schema_must_be_serializable():
    iface = _interface()
    iface["methods"][0]["returns_schema"] = {"bad": object()}
    with pytest.raises(AppSpecError) as exc:
        parse_services_descriptor({"provides": [iface]})
    assert "无法序列化" in exc.value.reason


def test_services_optional_sides():
    desc = parse_services_descriptor({})
    assert desc.provides == () and desc.requires == ()


# --------------------------------------------------------------------------------------
# 摘要确定性
# --------------------------------------------------------------------------------------
def test_contract_digest_deterministic():
    a = _provides()
    b = _provides()
    assert a is not b
    assert contract_digest(a) == contract_digest(b)
    assert len(contract_digest(a)) == 64  # sha256 hex


def test_contract_digest_key_order_independent():
    iface = _interface()
    shuffled = json.loads(json.dumps(iface))  # 深拷贝
    shuffled["methods"][0]["params_schema"] = {
        "properties": {"draft": {"type": "object"}}, "type": "object"}  # 键顺序颠倒
    shuffled["methods"][0] = {
        "returns_schema": shuffled["methods"][0]["returns_schema"],
        "name": "render",
        "params_schema": shuffled["methods"][0]["params_schema"]}
    d1 = parse_services_descriptor({"provides": [iface]})
    d2 = parse_services_descriptor({"provides": [shuffled]})
    assert contract_digest(d1) == contract_digest(d2)


def test_contract_digest_differs_on_content():
    assert contract_digest(_provides(major=1)) != contract_digest(_provides(major=2))
    assert contract_digest(_provides(methods=("render",))) != \
        contract_digest(_provides(methods=("render", "preview")))


def test_app_manifest_digest_deterministic():
    assert app_manifest_digest(_manifest()) == app_manifest_digest(_manifest())


def test_app_manifest_digest_key_order_independent():
    spec = _spec_manifest()
    shuffled = {
        "bindings": [
            {"major": 1, "provider": "layout_ts", "service": SERVICE,
             "alias": "layout", "consumer": "editor_py"},
        ],
        "components": {"layout_ts": "1.3.2", "editor_py": "1.0.0"},
        "format": 1, "entry_component": "editor_py", "version": "1.0.0", "id": "group_journal",
    }
    assert app_manifest_digest(parse_app_manifest(spec)) == \
        app_manifest_digest(parse_app_manifest(shuffled))


def test_app_manifest_digest_differs_on_content():
    assert app_manifest_digest(_manifest()) != app_manifest_digest(_manifest(version="1.0.1"))
    assert app_manifest_digest(_manifest()) != \
        app_manifest_digest(_manifest(components={"editor_py": "1.0.0", "layout_ts": "1.4.0"}))


def test_app_manifest_digest_includes_extras():
    base = _manifest()
    with_extra = _manifest(_spec_manifest() | {"platform_artifacts": {"linux_x64": {}}})
    assert app_manifest_digest(base) != app_manifest_digest(with_extra)


# --------------------------------------------------------------------------------------
# resolve_bindings：冲突检测
# --------------------------------------------------------------------------------------
def test_resolve_group_journal_ok():
    """合法多组件解析（群刊：editor_py requires layout → layout_ts provides）。[CODE]"""
    manifest = _manifest()
    component_services = {
        "editor_py": parse_services_descriptor(
            _load_json(FIXTURE_DIR / "components" / "editor_py" / "services.json")),
        "layout_ts": parse_services_descriptor(
            _load_json(FIXTURE_DIR / "components" / "layout_ts" / "services.json")),
    }
    result = resolve_bindings(manifest, component_services)
    assert result.ok
    assert result.errors == ()
    (binding,) = result.bindings
    assert (binding.consumer, binding.alias, binding.service, binding.major, binding.provider) == \
        ("editor_py", "layout", SERVICE, 1, "layout_ts")
    assert binding.consumer_version == "1.0.0"
    assert binding.provider_version == "1.3.2"
    assert result.platform_artifacts == {}   # 预留字段，本 wave 恒空


def test_resolve_respects_default_alias_without_binding():
    """无清单绑定时，唯一候选自动解析，alias 取服务名末段。[CODE]"""
    data = _spec_manifest()
    data["bindings"] = []
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(), "layout_ts": _provides()},
    )
    assert result.ok
    (binding,) = result.bindings
    assert binding.alias == "layout"
    assert binding.provider == "layout_ts"


def test_resolve_missing_service():
    """冲突一：没有任何组件提供 requires 声明的服务。[CODE]"""
    data = _spec_manifest()
    data["bindings"] = []
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(),
         "layout_ts": _provides("flowerie.journal.other", 1)},
    )
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_MISSING_SERVICE
    assert error.service == SERVICE
    assert "editor_py" in error.components


def test_resolve_ambiguous_binding():
    """冲突二：多候选且清单未显式选择提供方 → ambiguous_binding 列出候选。[CODE]"""
    data = _spec_manifest()
    data["components"]["layout_go"] = "0.9.0"
    data["bindings"] = []
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(), "layout_ts": _provides(), "layout_go": _provides()},
    )
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_AMBIGUOUS_BINDING
    assert sorted(error.candidates) == ["layout_go", "layout_ts"]


def test_resolve_ambiguous_resolved_by_explicit_binding():
    """歧义可由清单绑定显式选择提供方消解（§6.3「确定性」）。[CODE]"""
    data = _spec_manifest()
    data["components"]["layout_go"] = "0.9.0"
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(), "layout_ts": _provides(), "layout_go": _provides()},
    )
    assert result.ok
    (binding,) = result.bindings
    assert binding.provider == "layout_ts" and binding.alias == "layout"


def test_resolve_major_mismatch_requires_vs_candidate():
    """冲突三：唯一候选的主版本不符（requires 1，仅提供 2）。[CODE]"""
    data = _spec_manifest()
    data["bindings"] = []
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(major=1), "layout_ts": _provides(major=2)},
    )
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_MAJOR_MISMATCH
    assert "layout_ts@2" in error.candidates


def test_resolve_major_mismatch_binding_vs_declared_major():
    """冲突三（另一面）：清单绑定 major 与消费者 requires 的主版本不一致。[CODE]"""
    data = _spec_manifest()
    data["bindings"][0]["major"] = 2
    manifest = _manifest(data)
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(major=1), "layout_ts": _provides(major=2)},
    )
    assert not result.ok
    assert any(e.kind == KIND_MAJOR_MISMATCH for e in result.errors)


def test_resolve_cycle():
    """冲突四：依赖图成环（a → b → a），列出环路径。[CODE]"""
    data = {
        "format": 1, "id": "cycle_app", "version": "1.0.0", "entry_component": "a",
        "components": {"a": "1.0.0", "b": "1.0.0"},
        "bindings": [
            {"consumer": "a", "alias": "s1", "service": "flowerie.x.s1",
             "major": 1, "provider": "b"},
            {"consumer": "b", "alias": "s2", "service": "flowerie.x.s2",
             "major": 1, "provider": "a"},
        ],
    }
    result = resolve_bindings(parse_app_manifest(data), {})
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_CYCLE
    assert list(error.chain) == ["a", "b", "a"]


def test_resolve_self_loop():
    """冲突五：自环（组件消费自己提供的服务）。[CODE]"""
    data = {
        "format": 1, "id": "self_app", "version": "1.0.0", "entry_component": "a",
        "components": {"a": "1.0.0"},
        "bindings": [
            {"consumer": "a", "alias": "s1", "service": "flowerie.x.s1",
             "major": 1, "provider": "a"},
        ],
    }
    result = resolve_bindings(parse_app_manifest(data), {})
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_CYCLE
    assert list(error.chain) == ["a", "a"]


def test_resolve_binding_provider_not_declaring_service():
    """清单绑定存在，但提供方 services.json 未声明该服务 → missing_service。[CODE]"""
    manifest = _manifest()
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(), "layout_ts": parse_services_descriptor({})},
    )
    assert not result.ok
    (error,) = result.errors
    assert error.kind == KIND_MISSING_SERVICE
    assert error.components == ("editor_py", "layout_ts")


def test_resolve_ignores_descriptors_outside_manifest():
    """component_services 里不在 manifest.components 内的条目被忽略。[CODE]"""
    manifest = _manifest()
    result = resolve_bindings(
        manifest,
        {"editor_py": _requires(), "layout_ts": _provides(),
         "stranger": _provides()},   # 不属于本应用
    )
    assert result.ok


def test_resolve_rejects_bad_descriptor_type():
    manifest = _manifest()
    with pytest.raises(AppSpecError):
        resolve_bindings(manifest, {"layout_ts": {"provides": []}})


def test_resolve_rejects_bad_manifest_type():
    with pytest.raises(AppSpecError):
        resolve_bindings({"format": 1}, {})


def test_conflict_error_is_displayable():
    """ConflictError 的字段足以直接给安装页展示冲突链。[CODE]"""
    error = ConflictError(kind=KIND_AMBIGUOUS_BINDING, message="m",
                          components=("c", "p1", "p2"), service="s",
                          candidates=("p1", "p2"))
    assert error.kind == KIND_AMBIGUOUS_BINDING
    assert "m" in str(error)


def test_resolve_result_frozen():
    result = ResolveResult(ok=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.ok = False   # type: ignore[misc]


def test_app_manifest_format_constant():
    assert APP_MANIFEST_FORMAT == 1
