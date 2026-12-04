"""`src/plugins/app_lock.py` 锁文件测试（§6.3 表格 `flowerie.lock.json` 行 + 「确定性」+ 「绑定和调用」）。

覆盖：build → write → read 闭环；聚合哈希顺序无关性与缓存/字节码/符号链接过滤；
verify 成功与三类失败定位（聚合 sha256 / 契约摘要 / 版本精确性）；host 摘要无隐私；
离线验证（独立目录，仅凭组件文件 + 锁文件）；extras 平台产物透传；仓库真实应用样例
（tests/app_fixtures/cli_app）的完整闭环。

证据等级：[CODE]（纯函数单元测试，临时目录，无真机、无网络、无部署库）。
"""

import getpass
import json
import shutil
import socket
import sys
from pathlib import Path

import pytest

from src.plugins.app_lock import (
    LOCK_FORMAT,
    LOCK_NAME,
    LockedBinding,
    LockError,
    LockFile,
    build_lock,
    collect_component_files,
    component_sha256,
    host_summary,
    read_lock,
    verify_lock,
    verify_lock_offline,
    write_lock,
)
from src.plugins.app_spec import (
    parse_app_manifest,
    parse_services_descriptor,
    resolve_bindings,
)

FIXTURE_DIR = Path(__file__).parent / "app_fixtures" / "cli_app"

EDITOR_MANIFEST = {
    "id": "editor_py",
    "name": "Editor",
    "version": "1.0.0",
    "runtime": "python",
    "entry": "plugin.py",
    "api_version": "1",
    "permissions": ["read_message"],
}
WORKER_MANIFEST = dict(EDITOR_MANIFEST, id="layout_ts", name="Layout")
SERVICE = "flowerie.journal.layout"


def _app_spec(*, version="1.0.0", components=None, extras=None):
    data = {
        "format": 1,
        "id": "group_journal",
        "version": version,
        "entry_component": "editor_py",
        "components": components or {"editor_py": "1.0.0", "layout_ts": "1.3.2"},
        "bindings": [
            {"consumer": "editor_py", "alias": "layout", "service": SERVICE, "major": 1, "provider": "layout_ts"},
        ],
    }
    if extras:
        data.update(extras)
    return data


def _services(area, service=SERVICE, major=1, methods=("render",)):
    return {
        area: [
            {
                "service": service,
                "major": major,
                "methods": [
                    {"name": m, "params_schema": {"type": "object"}, "returns_schema": {"type": "object"}}
                    for m in methods
                ],
            }
        ]
    }


def _layout_requires(major=1):
    return {
        "requires": [
            {
                "service": SERVICE,
                "major": major,
                "methods": [
                    {"name": "render", "params_schema": {"type": "object"}, "returns_schema": {"type": "object"}}
                ],
            }
        ]
    }


def _make_app(
    root: Path,
    *,
    with_manifests: bool = True,
    editor_manifest_version: str = "1.0.0",
    layout_manifest_version: str = "1.3.2",
) -> Path:
    """在 root 建一个合法应用目录（flowerie.app.json + components/<cid>/...）。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "flowerie.app.json").write_text(json.dumps(_app_spec(), ensure_ascii=False, indent=2), encoding="utf-8")
    comp = root / "components" / "editor_py"
    comp.mkdir(parents=True)
    (comp / "plugin.py").write_text("def render(draft):\n    return []\n", encoding="utf-8")
    (comp / "services.json").write_text(json.dumps(_layout_requires()), encoding="utf-8")
    if with_manifests:
        (comp / "manifest.json").write_text(
            json.dumps(dict(EDITOR_MANIFEST, version=editor_manifest_version)), encoding="utf-8"
        )
    comp = root / "components" / "layout_ts"
    comp.mkdir(parents=True)
    (comp / "plugin.ts").write_text("export function render(draft) { return []; }\n", encoding="utf-8")
    (comp / "services.json").write_text(json.dumps(_services("provides")), encoding="utf-8")
    if with_manifests:
        (comp / "manifest.json").write_text(
            json.dumps(dict(WORKER_MANIFEST, version=layout_manifest_version)), encoding="utf-8"
        )
    return root


def _component_files(root: Path, spec: dict | None = None) -> dict:
    if spec is None:
        spec = json.loads((root / "flowerie.app.json").read_text(encoding="utf-8"))
    return {cid: collect_component_files(root / "components" / cid) for cid in spec["components"]}


def _resolve(root: Path, spec: dict | None = None):
    if spec is None:
        spec = json.loads((root / "flowerie.app.json").read_text(encoding="utf-8"))
    manifest = parse_app_manifest(spec)
    services = {}
    for cid in manifest.components:
        path = root / "components" / cid / "services.json"
        services[cid] = (
            parse_services_descriptor(json.loads(path.read_text(encoding="utf-8")))
            if path.is_file()
            else parse_services_descriptor({})
        )
    return manifest, resolve_bindings(manifest, services)


def _build(root: Path, *, deployment_id="dep_001", revision=1, spec=None) -> LockFile:
    manifest, resolved = _resolve(root, spec)
    return build_lock(manifest, resolved, _component_files(root), deployment_id=deployment_id, revision=revision)


# ---------------------------------------------------------------------------
# build → write → read 闭环
# ---------------------------------------------------------------------------


def test_build_write_read_roundtrip(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    dest = write_lock(lock, tmp_path / "export" / LOCK_NAME)
    assert dest.is_file()
    read = read_lock(dest)
    assert read == lock
    assert read.format == LOCK_FORMAT == 1
    assert read.app_id == "group_journal"
    assert read.app_version == "1.0.0"
    assert read.deployment_id == "dep_001"
    assert read.revision == 1
    assert {c.component_id for c in read.components} == {"editor_py", "layout_ts"}
    assert {c.version for c in read.components} == {"1.0.0", "1.3.2"}


def test_lock_json_is_canonical(tmp_path):
    """落盘 JSON：排序键、缩进 2、ensure_ascii=False、顶层键集合确定。"""
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    dest = write_lock(lock, tmp_path / LOCK_NAME)
    text = dest.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert '\n  "app_id"' in text  # 缩进 2
    data = json.loads(text)
    assert data == lock.to_dict()
    assert set(data) == {
        "format",
        "app_id",
        "app_version",
        "deployment_id",
        "revision",
        "generated_at",
        "components",
        "bindings",
        "host",
    }
    # 规范化：重新以相同规则序列化得到字节级一致的正文（排序键 + 缩进 2）
    assert json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) == text[:-1]


def test_bindings_carry_consumer_provider_versions(tmp_path):
    """LockedBinding 固化解析结果（§6.3「绑定和调用」），含消费/提供方组件版本。"""
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    assert lock.bindings == (
        LockedBinding(
            alias="layout",
            service=SERVICE,
            major=1,
            provider_component="layout_ts",
            provider_version="1.3.2",
            consumer_component="editor_py",
            consumer_version="1.0.0",
        ),
    )


def test_build_lock_rejects_unresolved_conflicts(tmp_path):
    app = _make_app(tmp_path / "app")
    # 提供方主版本改为 2 → major_mismatch 冲突
    (app / "components" / "layout_ts" / "services.json").write_text(
        json.dumps(_services("provides", major=2)), encoding="utf-8"
    )
    manifest, resolved = _resolve(app)
    assert not resolved.ok
    with pytest.raises(LockError) as exc:
        build_lock(manifest, resolved, _component_files(app), deployment_id="dep_001", revision=1)
    assert exc.value.field == "resolved"


def test_build_lock_rejects_missing_component_files(tmp_path):
    app = _make_app(tmp_path / "app")
    manifest, resolved = _resolve(app)
    files = _component_files(app)
    del files["layout_ts"]
    with pytest.raises(LockError) as exc:
        build_lock(manifest, resolved, files, deployment_id="dep_001", revision=1)
    assert exc.value.field == "component_files"
    assert "layout_ts" in str(exc.value)


# ---------------------------------------------------------------------------
# 聚合哈希：确定性与过滤
# ---------------------------------------------------------------------------


def test_aggregate_is_order_independent(tmp_path):
    """同文件不同遍历顺序 → 相同聚合哈希（§6.3「确定性」）。"""
    app = _make_app(tmp_path / "app")
    files = collect_component_files(app / "components" / "editor_py")
    shuffled = list(reversed(files))
    other = [files[2], files[0], files[1]] if len(files) == 3 else shuffled
    assert component_sha256(files) == component_sha256(shuffled) == component_sha256(other)
    # build_lock 对同一组件目录的两次（顺序不同的）输入产生相同 components
    manifest, resolved = _resolve(app)
    lock_a = build_lock(
        manifest,
        resolved,
        {"editor_py": files, "layout_ts": collect_component_files(app / "components" / "layout_ts")},
        deployment_id="d",
        revision=1,
    )
    lock_b = build_lock(
        manifest,
        resolved,
        {"editor_py": shuffled, "layout_ts": list(reversed(collect_component_files(app / "components" / "layout_ts")))},
        deployment_id="d",
        revision=1,
    )
    assert [c.sha256 for c in lock_a.components] == [c.sha256 for c in lock_b.components]


def test_aggregate_skips_pycache_pyc_pyo_and_symlinks(tmp_path):
    app = _make_app(tmp_path / "app")
    comp = app / "components" / "editor_py"
    clean = collect_component_files(comp)
    (comp / "__pycache__").mkdir()
    (comp / "__pycache__" / "plugin.cpython-314.pyc").write_bytes(b"\x00" * 16)
    (comp / "stale.pyo").write_bytes(b"\x00" * 16)
    (comp / "nested").mkdir()
    (comp / "nested" / "__pycache__").mkdir()
    (comp / "nested" / "__pycache__" / "inner.pyc").write_text("ignored", encoding="utf-8")
    (comp / "linked.py").symlink_to(comp / "plugin.py")
    dirty = collect_component_files(comp)
    assert dirty == clean  # 收集即过滤
    assert component_sha256(dirty) == component_sha256(clean)
    # 手动塞入缓存/符号链接文件同样被 component_sha256 过滤
    assert component_sha256(dirty + [comp / "stale.pyo", comp / "linked.py"]) == component_sha256(clean)


def test_aggregate_detects_added_file(tmp_path):
    """聚合覆盖组件目录全部文件——新增文件必然改变摘要（离线复现可信的前提）。"""
    app = _make_app(tmp_path / "app")
    comp = app / "components" / "editor_py"
    before = component_sha256(collect_component_files(comp))
    (comp / "extra.json").write_text("{}", encoding="utf-8")
    after = component_sha256(collect_component_files(comp))
    assert before != after


# ---------------------------------------------------------------------------
# verify_lock：成功与故障定位
# ---------------------------------------------------------------------------


def test_verify_lock_ok(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    result = verify_lock(lock, _component_files(app))
    assert result.ok
    assert result.failures == ()
    assert result.messages == []


def test_verify_lock_reports_tampered_file(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    (app / "components" / "editor_py" / "plugin.py").write_text("def render(draft):\n    return 1\n", encoding="utf-8")
    result = verify_lock(lock, _component_files(app))
    assert not result.ok
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.component_id == "editor_py"
    assert failure.field == "sha256"
    assert failure.expected == lock.components[0].sha256
    assert "editor_py" in result.messages[0]


def test_verify_lock_reports_contract_digest_mismatch(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    # 伪造 services.json：provides 主版本不变但删除全部方法 → 摘要变化
    # （services.json 本身也是被哈希的文件，因此 sha256 字段也会一并触发）
    (app / "components" / "layout_ts" / "services.json").write_text(
        json.dumps(_services("provides", methods=())), encoding="utf-8"
    )
    result = verify_lock(lock, _component_files(app))
    assert not result.ok
    fields = {f.field for f in result.failures}
    assert "contract_digest" in fields
    digest_failures = [f for f in result.failures if f.field == "contract_digest"]
    assert len(digest_failures) == 1
    assert digest_failures[0].component_id == "layout_ts"
    assert any("contract_digest" in m for m in result.messages)


def test_verify_lock_reports_imprecise_version(tmp_path):
    """锁里 1.3.2、目录 manifest.json 是 1.3.3 → 版本不精确（§6.3「确定性」）。"""
    app = _make_app(tmp_path / "app", layout_manifest_version="1.3.3")
    lock = _build(app)
    # 锁定的是清单版本 1.3.2，磁盘清单被改成 1.3.3
    # （manifest.json 本身也是被哈希的文件，因此 sha256 字段也会一并触发）
    result = verify_lock(lock, _component_files(app))
    assert not result.ok
    version_failures = [f for f in result.failures if f.field == "version"]
    assert len(version_failures) == 1
    assert version_failures[0].component_id == "layout_ts"
    assert version_failures[0].expected == "1.3.2"
    assert version_failures[0].actual == "1.3.3"


def test_verify_lock_reports_missing_component_files(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    files = _component_files(app)
    files["layout_ts"] = []
    result = verify_lock(lock, files)
    assert not result.ok
    assert result.failures[0].component_id == "layout_ts"
    assert result.failures[0].field == "files"


def test_verify_lock_aggregates_multiple_failures(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    (app / "components" / "editor_py" / "plugin.py").write_text("tampered", encoding="utf-8")
    (app / "components" / "layout_ts" / "manifest.json").write_text(
        json.dumps(dict(WORKER_MANIFEST, version="9.9.9")), encoding="utf-8"
    )
    result = verify_lock(lock, _component_files(app))
    assert not result.ok
    fields = {(f.component_id, f.field) for f in result.failures}
    # manifest.json 被改 → sha256 与 version 字段同时触发；plugin.py 被改 → sha256
    assert {("editor_py", "sha256"), ("layout_ts", "version"), ("layout_ts", "sha256")} <= fields


# ---------------------------------------------------------------------------
# read_lock 校验
# ---------------------------------------------------------------------------


def _tamper(path: Path, mutator) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    mutator(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize(
    "mutator, field",
    [
        (lambda d: d.__setitem__("format", 2), "format"),
        (lambda d: d.__setitem__("format", "1"), "format"),
        (lambda d: d.__setitem__("components", []), "components"),
        (lambda d: d["components"][0].__setitem__("sha256", "zz" * 32), "components[0].sha256"),
        (lambda d: d["components"][0].__setitem__("contract_digest", "ab"), "components[0].contract_digest"),
        (lambda d: d["components"][0].__setitem__("version", "1.0"), "components[0].version"),
        (lambda d: d["bindings"][0].__setitem__("major", 0), "bindings[0].major"),
        (lambda d: d["bindings"][0].__setitem__("provider_component", "ghost"), "bindings[0].provider_component"),
        (lambda d: d.__setitem__("unknown_key", 1), "$"),
        (lambda d: d.__setitem__("revision", 0), "revision"),
    ],
)
def test_read_lock_rejects_inconsistent_payload(tmp_path, mutator, field):
    app = _make_app(tmp_path / "app")
    dest = write_lock(_build(app), tmp_path / LOCK_NAME)
    _tamper(dest, mutator)
    with pytest.raises(LockError) as exc:
        read_lock(dest)
    assert exc.value.field == field


def test_read_lock_rejects_missing_and_bad_json(tmp_path):
    with pytest.raises(LockError):
        read_lock(tmp_path / "nope.lock")
    bad = tmp_path / LOCK_NAME
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(LockError) as exc:
        read_lock(bad)
    assert exc.value.field == "$"


# ---------------------------------------------------------------------------
# host 摘要：无隐私
# ---------------------------------------------------------------------------


def test_host_summary_has_no_private_data():
    host = host_summary()
    assert host["python_version"] == sys.version.split()[0]
    assert host["platform"] == sys.platform
    blob = json.dumps(host, ensure_ascii=False)
    hostname = socket.gethostname()
    try:
        user = getpass.getuser()
    except OSError:  # 无 tty/无 pwd 记录的极端环境
        user = None
    for secret in (hostname, user, "username", "hostname", "user@"):
        if secret:
            assert secret not in blob
    # 只有两个键，均为生成环境的技术摘要；无 user@host 形状
    assert set(host) == {"python_version", "platform"}
    assert "@" not in blob


def test_lock_file_omits_group_and_business_data(tmp_path):
    """群号、操作员授权和业务数据保存在本机——锁文件结构里根本没有这些键。"""
    app = _make_app(tmp_path / "app")
    data = json.loads(write_lock(_build(app), tmp_path / LOCK_NAME).read_text(encoding="utf-8"))
    assert set(data) == {
        "format",
        "app_id",
        "app_version",
        "deployment_id",
        "revision",
        "generated_at",
        "components",
        "bindings",
        "host",
    }
    for comp in data["components"]:
        assert set(comp) == {"component_id", "version", "sha256", "platform_artifacts", "contract_digest"}
    for binding in data["bindings"]:
        assert set(binding) == {
            "alias",
            "service",
            "major",
            "provider_component",
            "provider_version",
            "consumer_component",
            "consumer_version",
        }
    blob = json.dumps(data, ensure_ascii=False).lower()
    for token in (
        "operator",
        "permission",
        "authoriz",
        "group_id",
        "chat_id",
        "session",
        "secret",
        "token",
        "credential",
    ):
        assert token not in blob


# ---------------------------------------------------------------------------
# extras 平台产物透传
# ---------------------------------------------------------------------------


def test_platform_artifacts_passthrough(tmp_path):
    extras = {
        "platform_artifacts": {
            "linux_x64": {"editor_py": "dist/editor_py.zip", "layout_ts": "dist/layout_ts.zip"},
            "win_x64": {"editor_py": "dist\\editor_py.zip"},
        }
    }
    app = _make_app(tmp_path / "app")
    manifest, resolved = _resolve(app, _app_spec(extras=extras))
    lock = build_lock(manifest, resolved, _component_files(app), deployment_id="dep_001", revision=1)
    by_id = {c.component_id: c for c in lock.components}
    assert by_id["editor_py"].platform_artifacts == {
        "linux_x64": "dist/editor_py.zip",
        "win_x64": "dist\\editor_py.zip",
    }
    assert by_id["layout_ts"].platform_artifacts == {"linux_x64": "dist/layout_ts.zip"}
    # 透传后可序列化、可读回
    read = read_lock(write_lock(lock, tmp_path / LOCK_NAME))
    assert read == lock


def test_platform_artifacts_absent_by_default(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    assert all(c.platform_artifacts == {} for c in lock.components)


# ---------------------------------------------------------------------------
# 离线复现（verify_lock_offline）
# ---------------------------------------------------------------------------


def test_offline_verify_on_copied_directory(tmp_path):
    """模拟另一台同平台机器：导出锁 + 复制组件目录，不依赖原路径/数据库。"""
    app = _make_app(tmp_path / "machine_a" / "app")
    lock = _build(app)
    exported = write_lock(lock, tmp_path / "export" / LOCK_NAME)
    machine_b = tmp_path / "machine_b"
    (machine_b / "app").mkdir(parents=True)
    for item in (app / "flowerie.app.json", app / "components"):
        target = machine_b / "app" / item.name
        if item.is_dir():
            _copy_tree(item, target)
        else:
            target.write_bytes(item.read_bytes())
    assert verify_lock_offline(read_lock(exported), machine_b / "app").ok


def test_offline_verify_detects_tamper_and_missing_component(tmp_path):
    app = _make_app(tmp_path / "machine_a" / "app")
    lock = _build(app)
    dest = write_lock(lock, tmp_path / "export" / LOCK_NAME)
    machine_b = tmp_path / "machine_b"
    _copy_tree(app, machine_b / "app")
    # 篡改一个文件
    (machine_b / "app" / "components" / "layout_ts" / "plugin.ts").write_text(
        "export function render(draft) { return null; }\n", encoding="utf-8"
    )
    result = verify_lock_offline(read_lock(dest), machine_b / "app")
    assert not result.ok
    assert result.failures[0].component_id == "layout_ts"
    assert result.failures[0].field == "sha256"
    # 删掉整个组件目录 → files 级失败
    _copy_tree(app, tmp_path / "machine_c" / "app")
    shutil.rmtree(tmp_path / "machine_c" / "app" / "components" / "editor_py")
    result = verify_lock_offline(read_lock(dest), tmp_path / "machine_c" / "app")
    assert not result.ok
    assert result.failures[0].component_id == "editor_py"
    assert result.failures[0].field == "files"


def test_offline_verify_ignores_caches_when_reproducing(tmp_path):
    """离线机器上多了 __pycache__/.pyc 产物，不影响复现验证（过滤生效）。"""
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    dest = write_lock(lock, tmp_path / LOCK_NAME)
    for cid in ("editor_py", "layout_ts"):
        comp = app / "components" / cid
        (comp / "__pycache__").mkdir(exist_ok=True)
        (comp / "__pycache__" / f"{cid}.cpython-314.pyc").write_bytes(b"\x00" * 8)
    assert verify_lock_offline(read_lock(dest), app).ok


def test_offline_verify_checks_app_level_mismatch(tmp_path):
    app = _make_app(tmp_path / "app")
    lock = _build(app)
    dest = write_lock(lock, tmp_path / LOCK_NAME)
    _tamper(app / "flowerie.app.json", lambda d: d.__setitem__("version", "2.0.0"))
    result = verify_lock_offline(read_lock(dest), app)
    assert not result.ok
    assert result.failures[0].field == "app_version"
    assert result.failures[0].component_id == ""


def _copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst)


# ---------------------------------------------------------------------------
# 仓库真实应用样例（tests/app_fixtures/cli_app）
# ---------------------------------------------------------------------------


def test_real_fixture_cli_app_full_cycle(tmp_path):
    """tests/app_fixtures/cli_app：解析 → resolve → 建锁 → 落盘 → 离线验证全绿。"""
    manifest, resolved = _resolve(FIXTURE_DIR)
    assert resolved.ok, resolved.errors
    files = {cid: collect_component_files(FIXTURE_DIR / "components" / cid) for cid in manifest.components}
    lock = build_lock(manifest, resolved, files, deployment_id="dep_cli", revision=1)
    dest = write_lock(lock, tmp_path / LOCK_NAME)
    assert read_lock(dest) == lock
    assert verify_lock(lock, files).ok
    # 离线：把组件目录复制到「另一台机器」的路径
    other = tmp_path / "other_machine" / "cli_app"
    _copy_tree(FIXTURE_DIR, other)
    assert verify_lock_offline(read_lock(dest), other).ok
    # 群刊示例样式的绑定结构
    assert lock.bindings[0].service == "flowerie.demo.greeter"
    assert lock.bindings[0].alias == "greeter"


def test_lock_file_is_json_serializable_and_stable(tmp_path):
    """LockFile.to_dict 可序列化；除 generated_at/host 外重复构建结果一致（确定性）。"""
    app = _make_app(tmp_path / "app")
    first = _build(app)
    second = _build(app, deployment_id="dep_001", revision=1)
    d1, d2 = first.to_dict(), second.to_dict()
    d1.pop("generated_at"), d2.pop("generated_at")
    assert d1 == d2
    json.dumps(d1, ensure_ascii=False, sort_keys=True)  # 可序列化，不抛异常
    # host 是 dict（可序列化），且只含两个技术键
    assert set(first.host) == {"python_version", "platform"}
