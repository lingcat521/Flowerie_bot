"""tests/test_app_lifecycle.py —— 3.0 托管模式卸载数据治理的单元测试。

覆盖 §6.4「主版本的公开行为变化」四句：默认卸载保留数据 / 显式删除数据 /
同 ID 新来源重新批准 / 恢复须明确选择原部署（且不重发）。全部用临时目录 +
真实 sqlite（apps.db / settings.db 均落盘，无 mock 事务）；进程控制经伪造的
``LifecycleRuntimeControl`` 注入（本模块不 import manager/runtime）。

真机卸载/清理回归（发布验收条件 6）需真机环境，本文件不 FAKE PASS。
"""
import hashlib
import json
import os
import sqlite3

import pytest

from src.plugins.app_deploy import DeploymentEngine, FrozenAppError
from src.plugins.app_lifecycle import LifecycleError, ManagedLifecycle

APP_ID = "group_journal"
OTHER_APP_ID = "other_app"
COMPONENTS = {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
EDITOR_PERMS = ["send_message", "storage", "read_memory"]


# ---------- 夹具与辅助 ----------
class FakeControl:
    """伪造的 LifecycleRuntimeControl：记录全部调用（断言「不重发」的依据）。"""

    def __init__(self, inflight: int = 0):
        self.calls: list[tuple] = []
        self.inflight = inflight
        self.stopped: list[str] = []

    def stop_deployment(self, app_id: str) -> bool:
        self.calls.append(("stop_deployment", app_id))
        self.stopped.append(app_id)
        return True

    def count_inflight(self, app_id: str) -> int:
        self.calls.append(("count_inflight", app_id))
        return self.inflight


def make_app(dest, app_id=APP_ID, *, versions=None, editor_perms=None):
    """在 dest 下生成托管应用主目录（flowerie.app.json + 组件，含组件 data/）。"""
    versions = versions or dict(COMPONENTS)
    editor_perms = EDITOR_PERMS if editor_perms is None else editor_perms
    app = {"format": 1, "id": app_id, "version": "1.0.0", "entry_component": "editor_py",
           "components": dict(versions),
           "bindings": [{"consumer": "editor_py", "alias": "layout",
                         "service": "flowerie.journal.layout", "major": 1,
                         "provider": "layout_ts"}]}
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "flowerie.app.json"), "w", encoding="utf-8") as f:
        json.dump(app, f, ensure_ascii=False)
    for comp, version in versions.items():
        comp_dir = os.path.join(dest, "components", comp)
        os.makedirs(comp_dir, exist_ok=True)
        manifest = {"api_version": "1", "id": comp, "name": comp, "version": version,
                    "runtime": "python", "entry": "main.py",
                    "permissions": (editor_perms if comp == "editor_py" else [])}
        with open(os.path.join(comp_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False)
        with open(os.path.join(comp_dir, "main.py"), "w", encoding="utf-8") as f:
            f.write("# component entry\n")
        if comp == "editor_py":
            services = {"requires": [{"service": "flowerie.journal.layout", "major": 1}]}
        else:
            services = {"provides": [{"service": "flowerie.journal.layout", "major": 1}]}
        with open(os.path.join(comp_dir, "services.json"), "w", encoding="utf-8") as f:
            json.dump(services, f, ensure_ascii=False)
    return dest


def make_settings_db(path, extra_apps=()):
    """创建真实 settings.db（plugins 注册表 + plugin_kv），写入归属 KV 行。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS plugins (
            id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
            approved_permissions TEXT NOT NULL DEFAULT '', protection TEXT NOT NULL DEFAULT 'normal',
            status TEXT NOT NULL DEFAULT 'discovered', install_source TEXT NOT NULL DEFAULT '',
            installed_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS plugin_kv (
            plugin_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY (plugin_id, key));
    """)
    kv_rows = [(APP_ID, "app:note", "v1"), ("editor_py", "draft:1", "hello"),
               ("editor_py", "state:last", "ok"), ("layout_ts", "cache:layout", "{}")]
    for app in extra_apps:
        kv_rows.append((app, f"{app}:note", "other"))
    conn.executemany("INSERT INTO plugin_kv VALUES (?,?,?,0)", kv_rows)
    conn.commit()
    conn.close()
    return path


def kv_keys(path, plugin_id):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT key FROM plugin_kv WHERE plugin_id=? ORDER BY key",
                            (plugin_id,)).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def install(engine, app_dir, **plan_kw):
    plan = engine.build_plan(str(app_dir), **plan_kw)
    assert plan.ok, [str(c) for c in plan.conflicts]
    candidate = engine.prepare_switch(plan)
    engine.activate(plan, candidate)
    return candidate


def bootstrap(tmp_path, *, versions=None, control=None):
    """装好一个运行中的托管应用：返回 (data_dir, engine, lifecycle, fake, app_dir, deployment_id)。"""
    data_dir = tmp_path / "data"
    settings_db = str(data_dir / "settings.db")
    make_settings_db(settings_db, extra_apps=("other_app",))
    engine = DeploymentEngine(str(data_dir))
    app_dir = data_dir / "apps" / APP_ID
    make_app(str(app_dir), versions=versions)
    storage = data_dir / "storage" / APP_ID
    storage.mkdir(parents=True)
    (storage / "k1.json").write_text("{}", encoding="utf-8")
    (app_dir / "components" / "editor_py" / "data" / "storage").mkdir(parents=True, exist_ok=True)
    (app_dir / "components" / "editor_py" / "data" / "storage" / "draft.json").write_text(
        '{"draft": "保留原位"}', encoding="utf-8")
    fake = control if control is not None else FakeControl()
    lifecycle = ManagedLifecycle(engine, runtime_control=fake)
    candidate = install(engine, app_dir)
    return data_dir, engine, lifecycle, fake, app_dir, candidate.deployment_id


def uninstall_ok(lifecycle, app_id=APP_ID, **kw):
    result = lifecycle.uninstall(app_id, **kw)
    assert result.ok, result.status
    return result


# ---------- 默认卸载：移除运行部署、撤销授权、保留数据 ----------
def test_uninstall_default_keeps_data(tmp_path):
    data_dir, engine, lifecycle, _, app_dir, dep_id = bootstrap(tmp_path)
    draft = app_dir / "components" / "editor_py" / "data" / "storage" / "draft.json"

    result = uninstall_ok(lifecycle, reason="试卸载")

    assert result.keep_data is True                       # §6.4 默认行为
    assert result.status == "uninstalled"
    assert draft.is_file()                                # 组件 data/ 保留原位
    assert draft.read_text(encoding="utf-8") == '{"draft": "保留原位"}'
    assert (data_dir / "storage" / APP_ID / "k1.json").is_file()   # 集中存储保留
    assert kv_keys(str(data_dir / "settings.db"), "editor_py") == ["draft:1", "state:last"]
    assert kv_keys(str(data_dir / "settings.db"), APP_ID) == ["app:note"]
    assert result.restore_point_path                      # 恢复点已导出
    assert os.path.isfile(result.restore_point_path)
    assert os.path.dirname(result.restore_point_path) == str(data_dir / "backups" / APP_ID)


def test_uninstall_revokes_authorization(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)

    result = uninstall_ok(lifecycle)

    assert result.bindings_revoked, "绑定应被撤销（记录）"
    assert "editor_py" in result.permissions_revoked
    assert engine.load_active(APP_ID) is None             # 运行部署已移除
    assert engine.is_active(dep_id) is False              # 宿主放行闸拒绝旧实例
    state = lifecycle.app_state(APP_ID)
    assert state["state"] == "uninstalled"
    assert state["revoked_bindings"] == result.bindings_revoked
    with pytest.raises(FrozenAppError):                   # 迟到动作被拒绝
        engine.gate(APP_ID, dep_id)


def test_uninstall_records_op_in_ops_log(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)

    result = uninstall_ok(lifecycle)

    assert result.op_id.startswith("op_")                 # 操作编号
    ops = {op["kind"]: op for op in engine.store.list_ops(dep_id)}
    assert "uninstall" in ops
    assert ops["uninstall"]["op_id"] == result.op_id
    assert ops["uninstall"]["status"] == "done"
    assert ops["uninstall"]["detail"]["keep_data"] is True
    assert ops["uninstall"]["detail"]["restore_point"] == result.restore_point_path


def test_uninstall_uses_injected_runtime_control(tmp_path):
    _, _, lifecycle, fake, _, _ = bootstrap(tmp_path, control=FakeControl(inflight=2))

    result = uninstall_ok(lifecycle)

    assert ("count_inflight", APP_ID) in fake.calls
    assert ("stop_deployment", APP_ID) in fake.calls
    assert fake.stopped == [APP_ID]
    assert result.runtime_stopped is True
    assert result.inflight == 2
    assert not [c for c in fake.calls if "send" in c[0]], "本模块不应触碰任何发送通道"


def test_uninstall_idempotent_second_call(tmp_path):
    _, _, lifecycle, fake, _, _ = bootstrap(tmp_path)

    first = uninstall_ok(lifecycle)
    second = lifecycle.uninstall(APP_ID, keep_data=True)

    assert second.ok is True
    assert second.status == "already_uninstalled"
    assert fake.stopped == [APP_ID]                       # 不重复停
    assert second.op_id == first.op_id


def test_uninstall_unknown_app_returns_not_found(tmp_path):
    _, _, lifecycle, fake, _, _ = bootstrap(tmp_path)

    result = lifecycle.uninstall("never_installed")

    assert result.ok is False
    assert result.status == "not_found"
    assert fake.stopped == []                             # 没动任何运行实例


def test_uninstall_rejects_path_injection_id(tmp_path):
    _, _, lifecycle, fake, _, _ = bootstrap(tmp_path)

    with pytest.raises(LifecycleError, match="非法"):
        lifecycle.uninstall("../../etc")

    assert fake.stopped == []


# ---------- 显式「删除数据」 ----------
def test_purge_deletes_data_after_restore_point(tmp_path):
    data_dir, engine, lifecycle, _, app_dir, dep_id = bootstrap(tmp_path)

    result = lifecycle.uninstall(APP_ID, keep_data=False, reason="彻底清理")

    assert result.ok and result.status == "purged"
    assert result.restore_point_path and os.path.isfile(result.restore_point_path)  # 先导出后删
    assert not app_dir.exists()                          # 组件目录已删
    assert not (data_dir / "storage" / APP_ID).exists()  # 集中存储已删
    assert not os.path.isdir(engine.candidate_dir(dep_id))   # 候选目录已删
    assert engine.candidate_dir(dep_id) in result.deleted["candidate_dirs"]
    assert kv_keys(str(data_dir / "settings.db"), "editor_py") == []   # 归属 KV 已删
    assert kv_keys(str(data_dir / "settings.db"), APP_ID) == []
    assert kv_keys(str(data_dir / "settings.db"), "other_app") == ["other_app:note"]  # 不误删
    assert lifecycle.app_state(APP_ID)["state"] == "purged"


def test_purge_refused_when_restore_point_export_fails(tmp_path):
    data_dir, engine, lifecycle, _, app_dir, dep_id = bootstrap(tmp_path)
    # 把恢复点输出目录占位为普通文件 → 导出必然失败
    os.makedirs(str(data_dir / "backups"), exist_ok=True)
    (data_dir / "backups" / APP_ID).write_text("blocked", encoding="utf-8")

    with pytest.raises(LifecycleError, match="恢复点导出失败"):
        lifecycle.uninstall(APP_ID, keep_data=False)

    # 删除被拒绝：数据、授权与运行状态全部保持原状
    assert (app_dir / "components" / "editor_py" / "data" / "storage" / "draft.json").is_file()
    assert kv_keys(str(data_dir / "settings.db"), "editor_py")
    assert engine.load_active(APP_ID) is not None
    assert lifecycle.app_state(APP_ID) is None
    ops = [op for op in engine.store.list_ops(dep_id) if op["kind"] == "uninstall"]
    assert ops and ops[-1]["status"] == "failed"         # 拒绝本身也记入操作记录


def test_purge_after_uninstall_promotes_to_purged(tmp_path):
    _, engine, lifecycle, _, app_dir, _ = bootstrap(tmp_path)

    uninstall_ok(lifecycle)                               # 默认卸载（保留数据）
    result = lifecycle.uninstall(APP_ID, keep_data=False) # 已卸载应用另选「删除数据」

    assert result.ok and result.status == "purged"
    assert not app_dir.exists()
    assert lifecycle.app_state(APP_ID)["state"] == "purged"


def test_uninstall_after_restore_stops_runtime_and_revokes(tmp_path):
    """恢复（restore）后再次卸载必须真正停实例/等待在途/撤销授权（不能因 state 非空跳过）。"""
    _, engine, lifecycle, fake, _, dep_id = bootstrap(tmp_path)
    uninstall_ok(lifecycle)
    restored = lifecycle.restore(APP_ID, dep_id, confirm=dep_id)
    assert restored.status == "restored" and engine.is_active(dep_id)
    fake.calls.clear()

    result = uninstall_ok(lifecycle)

    assert result.runtime_stopped is True
    assert ("count_inflight", APP_ID) in fake.calls
    assert ("stop_deployment", APP_ID) in fake.calls
    assert engine.load_active(APP_ID) is None
    assert engine.is_active(dep_id) is False
    assert result.bindings_revoked
    assert "editor_py" in result.permissions_revoked
    with pytest.raises(FrozenAppError):
        engine.gate(APP_ID, dep_id)


# ---------- 恢复：明确选择原部署，不重发 ----------
def test_restore_requires_explicit_confirm(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)
    uninstall_ok(lifecycle)

    with pytest.raises(LifecycleError, match="confirm 不匹配"):
        lifecycle.restore(APP_ID, dep_id, confirm="wrong-value")
    with pytest.raises(LifecycleError, match="confirm 不匹配"):
        lifecycle.restore(APP_ID, dep_id, confirm="")     # 防手滑：空确认一律拒绝
    assert engine.load_active(APP_ID) is None             # 拒绝后状态不变

    digest = hashlib.sha256(dep_id.encode("utf-8")).hexdigest()
    result = lifecycle.restore(APP_ID, dep_id, confirm=digest)   # 摘要形式确认
    assert result.status == "restored"


def test_restore_reactivates_chosen_deployment(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)
    uninstall_ok(lifecycle)

    result = lifecycle.restore(APP_ID, dep_id, confirm=dep_id)

    assert result.deployment_id == dep_id
    assert engine.is_active(dep_id) is True
    assert engine.load_active(APP_ID).deployment_id == dep_id
    state = lifecycle.app_state(APP_ID)
    assert state["state"] == "active"
    assert state["revoked_bindings"] == []                # 授权随恢复解除撤销
    ops = [op for op in engine.store.list_ops(dep_id) if op["kind"] == "restore"]
    assert ops and ops[-1]["status"] == "done"


def test_restore_lists_data_refs_and_affected_writes(tmp_path):
    _, engine, lifecycle, _, app_dir, dep_id = bootstrap(tmp_path)
    engine.note_outbound_message(dep_id, channel="qq", target="group:123456",
                                 message_id="mid-1", note="期刊已发")
    uninstall_ok(lifecycle)

    result = lifecycle.restore(APP_ID, dep_id, confirm=dep_id)

    kinds = {r["kind"] for r in result.data_refs}
    assert "file" in kinds and "kv" in kinds             # 候选 inventory 记账 + 组件 data/ 哈希
    file_refs = [r for r in result.data_refs if r["kind"] == "file" and r["sha256"]]
    assert file_refs, "组件 data/ 文件应带 sha256 快照引用"
    assert any(r["ref"].endswith("draft.json") for r in file_refs)
    affected_kinds = {w["kind"] for w in result.affected_writes}
    assert "op" in affected_kinds                        # 受影响写入由 ops_log 推导
    assert any("plugin_kv" in w["detail"] for w in result.affected_writes)
    assert result.restore_points                         # 恢复点路径已列出


def test_restore_does_not_resend_outbound_messages(tmp_path):
    _, engine, lifecycle, fake, _, dep_id = bootstrap(tmp_path)
    engine.note_outbound_message(dep_id, channel="qq", target="group:123456",
                                 message_id="mid-1", note="期刊已发")
    uninstall_ok(lifecycle)
    fake.calls.clear()                                   # 卸载已停过；看恢复阶段是否安静

    result = lifecycle.restore(APP_ID, dep_id, confirm=dep_id)

    # 已发消息原样展示、标记不重发
    assert len(result.outbound_messages) == 1
    msg = result.outbound_messages[0]
    assert msg["channel"] == "qq" and msg["message_id"] == "mid-1"
    assert msg["must_not_resend"] is True
    # ops_log 中的原始记录仍在（未丢失、未篡改；store.list_ops 已解析 detail）
    details = [op["detail"] for op in engine.store.list_ops(dep_id)]
    recorded = [m for d in details for m in d.get("outbound_messages", [])]
    assert recorded and recorded[0]["message_id"] == "mid-1"
    # 恢复全程不触碰任何发送通道（注入回调只有 stop/count_inflight）
    assert fake.calls == []
    restored_op = [op for op in engine.store.list_ops(dep_id) if op["kind"] == "restore"][-1]
    assert restored_op["detail"]["outbound_must_not_resend"] is True


def test_restore_rejects_wrong_deployment_and_purged_app(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)
    # 另一个应用的部署（不应被 APP_ID 的恢复接受）
    other_src = tmp_path / "src_other"
    make_app(str(other_src / OTHER_APP_ID), app_id=OTHER_APP_ID)
    other_dep = install(engine, other_src / OTHER_APP_ID).deployment_id
    # 一个仍处 candidate 状态的部署（本应用）
    stale_src = tmp_path / "src_stale"
    make_app(str(stale_src / APP_ID))
    stale_plan = engine.build_plan(str(stale_src / APP_ID))
    stale_candidate = engine.prepare_switch(stale_plan)
    uninstall_ok(lifecycle)

    with pytest.raises(LifecycleError, match="不属于应用"):
        lifecycle.restore(APP_ID, "deploy_00000000", confirm="deploy_00000000")
    with pytest.raises(LifecycleError, match="不属于应用"):
        lifecycle.restore(APP_ID, other_dep, confirm=other_dep)
    with pytest.raises(LifecycleError, match="不可恢复"):
        lifecycle.restore(APP_ID, stale_candidate.deployment_id,
                          confirm=stale_candidate.deployment_id)

    # purged 应用不可恢复（白盒置状态：模拟「删除数据」已完成）
    lifecycle._save_state(APP_ID, "purged", dep_id, False, "purged", revoked=None)
    with pytest.raises(LifecycleError, match="彻底删除"):
        lifecycle.restore(APP_ID, dep_id, confirm=dep_id)


def test_restore_refuses_running_app(tmp_path):
    _, _, lifecycle, _, _, dep_id = bootstrap(tmp_path)

    with pytest.raises(LifecycleError, match="未处于已卸载状态"):
        lifecycle.restore(APP_ID, dep_id, confirm=dep_id)


def test_restore_old_revision_of_uninstalled_app(tmp_path):
    """数据恢复须明确选择原部署：两个历史修订任选其一。"""
    _, engine, lifecycle, _, app_dir, dep_r1 = bootstrap(tmp_path)
    make_app(str(app_dir), versions={"editor_py": "1.1.0", "layout_ts": "1.3.2"})
    install(engine, app_dir)
    uninstall_ok(lifecycle)

    entries = {e.deployment_id: e for e in lifecycle.list_restorable(APP_ID)}
    assert set(entries) >= {dep_r1}                      # r1 也在可恢复清单
    result = lifecycle.restore(APP_ID, dep_r1, confirm=dep_r1)   # 明确选择 r1
    assert result.status == "restored" and result.revision == 1
    assert engine.load_active(APP_ID).deployment_id == dep_r1


# ---------- 同 ID 新来源重新批准 ----------
def test_check_resubscription(tmp_path):
    _, _, lifecycle, _, _, _ = bootstrap(tmp_path)

    # 无批准记录：首次来源也要批准
    fresh = lifecycle.check_resubscription(APP_ID, "sha256:aaa")
    assert fresh.requires_approval is True
    assert "无已批准来源记录" in fresh.hint

    lifecycle.record_source_approval(APP_ID, "sha256:aaa")
    same = lifecycle.check_resubscription(APP_ID, "sha256:aaa")
    assert same.requires_approval is False
    assert same.last_source_fingerprint == "sha256:aaa"

    different = lifecycle.check_resubscription(APP_ID, "sha256:bbb")
    assert different.requires_approval is True          # 同 ID 新来源须重新批准
    assert "sha256:aaa" in different.hint
    assert different.to_dict()["requires_approval"] is True


# ---------- 可恢复清单 ----------
def test_list_restorable_after_two_revisions(tmp_path):
    data_dir, engine, lifecycle, _, app_dir, dep_r1 = bootstrap(tmp_path)
    # 第二修订：升级 editor 版本并激活
    make_app(str(app_dir), versions={"editor_py": "1.1.0", "layout_ts": "1.3.2"})
    install(engine, app_dir)
    dep_r2 = engine.load_active(APP_ID).deployment_id
    uninstall_ok(lifecycle)

    entries = lifecycle.list_restorable(APP_ID)

    assert [e.revision for e in entries] == [1, 2]
    by_dep = {e.deployment_id: e for e in entries}
    assert by_dep[dep_r1].restorable is True and by_dep[dep_r2].restorable is True
    assert by_dep[dep_r1].component_versions["editor_py"] == "1.0.0"
    assert by_dep[dep_r2].component_versions["editor_py"] == "1.1.0"
    for entry in entries:
        assert entry.data_refs, "每个修订应带各自数据快照引用"
        assert entry.restore_points, "应列出恢复点路径"
        assert entry.restore_points[0].startswith(str(data_dir / "backups" / APP_ID))
    # purged 后条目仍在，但标记不可恢复（审计可见；白盒置状态避免真删数据）
    lifecycle._save_state(APP_ID, "purged", dep_r2, False, "purged", revoked=None)
    entries = lifecycle.list_restorable(APP_ID)
    assert entries and all(e.restorable is False for e in entries)


def test_list_restorable_excludes_current_running_revision(tmp_path):
    _, engine, lifecycle, _, _, _ = bootstrap(tmp_path)

    assert lifecycle.list_restorable(APP_ID) == []       # 运行中的当前修订不是恢复候选


# ---------- 结果可序列化 ----------
def test_results_are_serializable(tmp_path):
    _, engine, lifecycle, _, _, dep_id = bootstrap(tmp_path)
    engine.note_outbound_message(dep_id, channel="qq", target="g", message_id="m1")
    uninst = uninstall_ok(lifecycle)
    restorable = lifecycle.list_restorable(APP_ID)
    restored = lifecycle.restore(APP_ID, dep_id, confirm=dep_id)

    for obj in (uninst, restored, lifecycle.check_resubscription(APP_ID, "x"), restorable[0]):
        payload = json.dumps(obj.to_dict(), ensure_ascii=False)
        assert json.loads(payload)["app_id"] == APP_ID
    assert restored.to_dict()["outbound_messages"][0]["must_not_resend"] is True


# ---------- 硬门禁自检：本模块不 import manager/runtime ----------
def test_module_does_not_import_manager_or_runtime():
    import src.plugins.app_lifecycle as mod

    source = open(mod.__file__, encoding="utf-8").read()
    for banned in ("from src.plugins.manager", "import src.plugins.manager",
                   "from src.plugins.runtime", "import src.plugins.runtime"):
        assert banned not in source, f"硬门禁违反: {banned}"
