"""tests/test_app_deploy.py —— 应用部署计划与事务引擎的单元测试。

覆盖 §6.4 四条：生成计划 / 准备切换 / 整组激活 / 按数据情况回退。全部用临时目录
+ 真实 sqlite（无 mock 事务、无假网络）；真机升级回归（验收条件 6）不 FAKE PASS。

中断幂等性的证明方式见 test_activate_interrupt_is_idempotent：注入对存储层真实
连接的故障代理，在 ``BEGIN IMMEDIATE`` 之后、整组提交之前抛异常，随后断言活动
修订、候选状态与激活前一致（无混合状态），失败尝试记入 ops log，再次 activate
幂等成功（attempts 计数到 2）。
"""
import json
import os
import shutil
import sqlite3
import threading

import pytest

from src.plugins.app_deploy import (
    ActivationResult,
    AppDeployError,
    DataDowngradeError,
    DeploymentEngine,
    FrozenAppError,
    InstallPlan,
    PermissionDiff,
    PlanConflictError,
    RollbackResult,
)
from src.plugins.app_deploy_state import (
    AppDeploymentRecord,
    AppDeploymentStore,
    Deployment,
    new_deployment_id,
)

APP_ID = "group_journal"
DEFAULT_EDITOR_PERMS = ["group_command", "read_group_knowledge", "send_group"]


# ---------- 夹具 ----------
def make_app(dest, app_id=APP_ID, *, versions=None, editor_perms=None,
             bindings=None, data_version=1, layout_major=1, drop_provides=False,
             bad_services=False, bad_api=None, missing=(), entry="editor_py"):
    """在 dest 下生成「花璃群刊」式应用目录。"""
    versions = versions or {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
    editor_perms = DEFAULT_EDITOR_PERMS if editor_perms is None else editor_perms
    bindings = bindings if bindings is not None else [{
        "consumer": "editor_py", "alias": "layout",
        "service": "flowerie.journal.layout", "major": 1, "provider": "layout_ts"}]
    app = {"format": 1, "id": app_id, "version": "1.0.0", "entry_component": entry,
           "components": dict(versions), "bindings": bindings}
    if data_version != 1:
        app["data_version"] = data_version
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "flowerie.app.json"), "w", encoding="utf-8") as f:
        json.dump(app, f, ensure_ascii=False)
    for comp in versions:
        if comp in missing:
            continue
        comp_dir = os.path.join(dest, "components", comp)
        os.makedirs(comp_dir, exist_ok=True)
        manifest = {"api_version": "1", "id": comp, "version": versions[comp],
                    "permissions": (editor_perms if comp == "editor_py" else [])}
        if comp == "layout_ts" and bad_api:
            manifest["api_version"] = str(bad_api)
        with open(os.path.join(comp_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False)
        with open(os.path.join(comp_dir, "main.py"), "w", encoding="utf-8") as f:
            f.write("# component entry\n")
        if comp == "editor_py":
            services = {"requires": [{"service": "flowerie.journal.layout", "major": layout_major}]}
        else:
            provides = [] if drop_provides else [
                {"service": "flowerie.journal.layout", "major": layout_major}]
            services = {"provides": provides}
        spath = os.path.join(comp_dir, "services.json")
        with open(spath, "w", encoding="utf-8") as f:
            f.write("not-json{" if bad_services else json.dumps(services, ensure_ascii=False))
    return dest


def make_engine(data_dir, **kw):
    return DeploymentEngine(str(data_dir), **kw)


def installed_revision(engine, app_id=APP_ID):
    active = engine.load_active(app_id)
    return active.revision if active else None


def install_app(engine, app_dir, **plan_kw):
    plan = engine.build_plan(app_dir, **plan_kw)
    assert plan.ok, [str(c) for c in plan.conflicts]
    candidate = engine.prepare_switch(plan)
    result = engine.activate(plan, candidate)
    return plan, candidate, result


class FaultyTxn:
    """对存储层真实连接的代理：第 fail_after 次写操作之后抛异常（模拟崩溃）。"""

    def __init__(self, real, fail_after):
        self.real, self.fail_after, self.calls = real, fail_after, 0

    def _guard(self):
        self.calls += 1
        if self.calls > self.fail_after:
            raise RuntimeError("simulated mid-transaction crash")

    def execute(self, sql, *params):
        self._guard()
        return self.real.execute(sql, *params)

    def executemany(self, sql, params):
        self._guard()
        return self.real.executemany(sql, params)

    def commit(self):
        return self.real.commit()

    def rollback(self):
        return self.real.rollback()


# ---------- 部署状态模型 ----------
def test_deployment_model_roundtrip():
    dep = Deployment(new_deployment_id(), APP_ID, 3, "active",
                     {"editor_py": "1.0.0"}, data_version=2,
                     activated_at=100.0, superseded_at=None, failure_reason="")
    dep2 = Deployment.from_dict(dep.to_dict())
    assert dep2 == dep
    with pytest.raises(ValueError):
        Deployment("deploy_abc", APP_ID, 1, "bogus")
    with pytest.raises(ValueError):
        Deployment("deploy_abc", APP_ID, 0)


def test_app_deployment_record_roundtrip():
    dep = Deployment(new_deployment_id(), APP_ID, 1, "candidate", {"editor_py": "1.0.0"})
    record = AppDeploymentRecord.from_deployment(dep, now=42.0)
    as_dict = record.to_dict()
    assert as_dict["created_at"] == 42.0 and as_dict["updated_at"] == 42.0
    record2 = AppDeploymentRecord.from_dict(as_dict)
    assert record2.to_deployment() == dep
    assert record2 == record


def test_store_creates_schema_and_never_touches_settings(tmp_path):
    data_dir = tmp_path / "data"
    settings_db = data_dir / "settings.db"
    settings_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(settings_db))
    conn.execute("CREATE TABLE plugin_kv (plugin_id TEXT, key TEXT, value TEXT, updated_at REAL)")
    conn.execute("INSERT INTO plugin_kv VALUES ('editor_py','k','v',0)")
    conn.commit()
    before = conn.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
    conn.close()

    store = AppDeploymentStore(str(data_dir / "apps.db"))
    tables = {r[1] for r in store.connection().execute(
        "SELECT type,name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"deployments", "bindings", "app_permissions", "ops_log"} <= tables
    store.close()

    after = sqlite3.connect(str(settings_db)).execute("SELECT type,name,sql FROM sqlite_master").fetchall()
    assert before == after  # 既有库 schema 未被改动


def test_bindings_preserve_same_alias_across_consumers(tmp_path):
    """bindings 唯一键是 (consumer, alias)：不同 consumer 同 alias 不能互相覆盖。"""
    store = AppDeploymentStore(str(tmp_path / "apps.db"))
    dep_id = new_deployment_id()
    bindings = [
        {"consumer": "a", "alias": "layout", "service": "flowerie.demo.svc",
         "major": 1, "provider": "p1"},
        {"consumer": "b", "alias": "layout", "service": "flowerie.demo.svc",
         "major": 1, "provider": "p2"},
    ]
    with store.transaction() as conn:
        store.replace_bindings(dep_id, bindings, conn=conn)
    rows = store.list_bindings(dep_id)
    assert len(rows) == 2
    assert {(r["consumer_component"], r["provider_component"]) for r in rows} == {
        ("a", "p1"), ("b", "p2")}
    store.close()


def test_bindings_schema_migration_from_old_primary_key(tmp_path):
    """旧库 bindings 主键为 (deployment_id, alias)，打开时必须迁移而不丢数据。"""
    db_path = str(tmp_path / "apps.db")
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE bindings (
            deployment_id TEXT NOT NULL, alias TEXT NOT NULL, service TEXT NOT NULL,
            provider_component TEXT NOT NULL, consumer_component TEXT NOT NULL,
            major INTEGER NOT NULL, PRIMARY KEY (deployment_id, alias));
        INSERT INTO bindings VALUES ('d1','layout','flowerie.demo.svc','p1','a',1);
    """)
    conn.commit()
    conn.close()
    store = AppDeploymentStore(db_path)
    assert store.list_bindings("d1") == [{
        "alias": "layout", "service": "flowerie.demo.svc",
        "provider_component": "p1", "consumer_component": "a", "major": 1}]
    with store.transaction() as tx_conn:
        store.replace_bindings("d1", [
            {"consumer": "a", "alias": "layout", "service": "flowerie.demo.svc",
             "major": 1, "provider": "p1"},
            {"consumer": "b", "alias": "layout", "service": "flowerie.demo.svc",
             "major": 1, "provider": "p2"},
        ], conn=tx_conn)
    assert len(store.list_bindings("d1")) == 2
    store.close()


# ---------- 生成计划（§6.4 第 1 条） ----------
def test_build_plan_first_install(tmp_path):
    app_dir = make_app(tmp_path / "group_journal")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    assert isinstance(plan, InstallPlan) and plan.ok
    assert plan.component_versions == {"editor_py": "1.0.0", "layout_ts": "1.3.2"}
    assert plan.active_revision_snapshot is None  # 首装无活动版本
    assert len(plan.bindings) == 1
    kinds = [s.kind for s in plan.steps]
    assert kinds == ["check_app_manifest", "check_components", "check_interfaces",
                     "check_permissions", "check_disk"]
    assert all(s.status in ("done", "skipped") for s in plan.steps)
    # 首装：两个组件均为新增
    assert [c.component for c in plan.permissions.added] == ["editor_py", "layout_ts"]
    assert not plan.permissions.removed and not plan.permissions.changed
    engine.close()


def test_build_plan_rejects_traversal_and_bad_data_version(tmp_path):
    """默认宽松解析器也必须拒绝越界 id / 组件名，并把坏字段收敛为冲突而非抛异常。"""
    app_dir = tmp_path / "pkg"
    os.makedirs(app_dir / "components" / "main_py")
    with open(app_dir / "flowerie.app.json", "w", encoding="utf-8") as f:
        json.dump({"format": 1, "id": "../../escaped", "version": "1.0.0",
                   "entry_component": "../outside",
                   "components": {"../outside": "1.0.0"}, "bindings": []}, f)
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(str(app_dir))
    assert not plan.ok
    assert any("id 非法" in c.detail for c in plan.conflicts)
    assert plan.component_versions == {}
    bad_dv = tmp_path / "bad_dv"
    os.makedirs(bad_dv / "components" / "main_py")
    with open(bad_dv / "flowerie.app.json", "w", encoding="utf-8") as f:
        json.dump({"format": 1, "id": "bad_dv", "version": "1.0.0",
                   "entry_component": "main_py", "components": {"main_py": "1.0.0"},
                   "bindings": [], "data_version": "abc"}, f)
    plan2 = engine.build_plan(str(bad_dv))  # 不得抛 ValueError
    assert not plan2.ok
    assert any("data_version" in str(c) for c in plan2.conflicts)
    engine.close()


def test_build_plan_conflict_missing_component(tmp_path):
    app_dir = make_app(tmp_path / "group_journal", missing=("layout_ts",))
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    assert not plan.ok
    assert any(c.kind == "missing_component" for c in plan.conflicts)
    with pytest.raises(PlanConflictError):
        engine.prepare_switch(plan)
    engine.close()


def test_build_plan_conflict_bad_api_version(tmp_path):
    app_dir = make_app(tmp_path / "group_journal", bad_api="2")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    assert not plan.ok
    assert any(c.kind == "manifest" and "api_version" in c.detail for c in plan.conflicts)
    engine.close()


def test_build_plan_conflict_bad_services_json(tmp_path):
    app_dir = make_app(tmp_path / "group_journal", bad_services=True)
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    assert not plan.ok
    assert any(c.kind == "services" for c in plan.conflicts)
    engine.close()


def test_build_plan_conflict_unmet_interface(tmp_path):
    app_dir = make_app(tmp_path / "group_journal", drop_provides=True)
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    assert not plan.ok
    assert any(c.kind == "interface" for c in plan.conflicts)
    assert "flowerie.journal.layout" in plan.conflicts[0].detail
    engine.close()


def test_build_plan_conflict_disk_space(tmp_path):
    app_dir = make_app(tmp_path / "group_journal")
    engine = make_engine(tmp_path / "data", min_free_bytes=10 ** 18)  # 不可达的剩余空间
    plan = engine.build_plan(app_dir)
    assert not plan.ok
    assert any(c.kind == "disk" for c in plan.conflicts)
    engine.close()


def test_build_plan_permission_diff_three_classes(tmp_path):
    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "2.0.0",
                     "uploader_py": "0.9.0"}, editor_perms=["group_command", "read_group_knowledge"])
    engine = make_engine(tmp_path / "data")
    active = Deployment("deploy_old01", APP_ID, 1, "active",
                        {"editor_py": "1.0.0", "layout_ts": "1.3.2", "legacy_ts": "0.4.0"})
    engine.store.save_deployment(active)
    plan = engine.build_plan(app_dir_v2, active=active)
    assert plan.active_revision_snapshot == 1
    assert [c.component for c in plan.permissions.changed] == ["editor_py", "layout_ts"]
    assert [c.component for c in plan.permissions.added] == ["uploader_py"]
    assert [c.component for c in plan.permissions.removed] == ["legacy_ts"]
    changed = plan.permissions.changed[0]
    assert (changed.old_version, changed.new_version) == ("1.0.0", "1.0.1")
    assert changed.permissions == ["group_command", "read_group_knowledge"]
    engine.close()


def test_plan_diff_stale_and_refresh(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    active_r1 = Deployment("deploy_a0000001", APP_ID, 1, "active", {"editor_py": "1.0.0"})
    engine.store.save_deployment(active_r1)
    plan = engine.build_plan(app_dir, active=active_r1)
    assert plan.active_revision_snapshot == 1 and not plan.diff_stale(active_r1)
    # 审批期间活动版本已变（有人抢先升级到 r2）
    active_r2 = Deployment("deploy_a0000002", APP_ID, 2, "active", {"editor_py": "1.1.0"})
    engine.store.save_deployment(active_r2)
    assert plan.diff_stale(active_r2)
    refreshed = engine.refresh_diff(plan, active=active_r2)
    assert refreshed.active_revision_snapshot == 2 and not refreshed.diff_stale(active_r2)
    engine.close()


def test_injected_parser_and_resolver_callbacks(tmp_path):
    """解析器/解析必需接口的判定经 Callable 注入，引擎自身不 import app_spec。"""
    app_dir = make_app(tmp_path / "app")
    calls = []

    def strict_parser(data):
        calls.append(("parse", data.get("api_version", data.get("format"))))
        if "api_version" in data and str(data["api_version"]) != "1":
            raise ValueError("strict: bad api_version")
        return data

    def strict_resolver(services):
        calls.append(("resolve", sorted(services)))
        return []

    engine = make_engine(tmp_path / "data", manifest_parser=strict_parser,
                         interface_resolver=strict_resolver)
    plan = engine.build_plan(app_dir, manifest_parser=strict_parser,
                             interface_resolver=strict_resolver)
    assert plan.ok
    assert ("parse", "1") in calls and ("resolve", ["editor_py", "layout_ts"]) in calls
    engine.close()


# ---------- 准备切换（§6.4 第 2 条） ----------
def test_prepare_switch_creates_candidate_and_inventory(tmp_path):
    app_dir = make_app(tmp_path / "app")
    data_dir = tmp_path / "data"
    engine = make_engine(data_dir)
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)

    assert candidate.status == "candidate" and candidate.revision == 1
    assert candidate.deployment_id == plan.deployment_id
    assert installed_revision(engine) is None  # 候选不算活动记录
    cand_dir = engine.candidate_dir(candidate.deployment_id)
    assert os.path.isfile(os.path.join(cand_dir, "app", "flowerie.app.json"))
    assert os.path.isfile(os.path.join(cand_dir, "inventory.json"))
    inventory = json.load(open(os.path.join(cand_dir, "inventory.json"), encoding="utf-8"))
    assert inventory["app_id"] == APP_ID and inventory["deployment_id"] == plan.deployment_id
    copy_step = next(s for s in plan.steps if s.kind == "copy_files")
    assert copy_step.status == "done"
    engine.close()


def test_prepare_switch_is_idempotent(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    first = engine.prepare_switch(plan)
    second = engine.prepare_switch(plan)  # 同一计划重复执行
    assert second == first
    assert second.revision == first.revision == 1
    deps = engine.store.list_deployments(APP_ID)
    assert len(deps) == 1  # 没有重复行
    engine.close()


def test_prepare_switch_rejects_broken_candidate_copy(tmp_path, monkeypatch):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    # 复制后破坏副本中的组件清单 → 复验失败应清理候选目录并抛异常
    real_copytree = shutil.copytree

    def sabotaged(src, dst, *args, **kw):
        out = real_copytree(src, dst, *args, **kw)
        target = os.path.join(dst, "components", "editor_py", "manifest.json")
        if os.path.isfile(target):
            with open(target, "w", encoding="utf-8") as f:
                f.write("{corrupt")
        return out

    monkeypatch.setattr(shutil, "copytree", sabotaged)
    with pytest.raises(AppDeployError, match="候选副本校验失败"):
        engine.prepare_switch(plan)
    assert not os.path.isdir(engine.candidate_dir(plan.deployment_id))
    engine.close()


def test_inventory_accounts_storage_kv_and_uploads(tmp_path):
    app_dir = make_app(tmp_path / "app")
    data_dir = tmp_path / "data"
    engine = make_engine(data_dir)
    # 归属数据：storage + 配置覆盖层 + webui 上传 + plugin_kv 归属行
    storage = data_dir / "storage" / APP_ID
    storage.mkdir(parents=True)
    (storage / "drafts").mkdir()
    (storage / "drafts" / "a.json").write_text("{}")
    (storage / "config.json").write_text("{}")
    webui = data_dir / "webui" / APP_ID
    webui.mkdir(parents=True)
    (webui / "cover.png").write_bytes(b"x" * 10)
    settings_db = data_dir / "settings.db"
    conn = sqlite3.connect(str(settings_db))
    conn.execute("CREATE TABLE plugin_kv (plugin_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, "
                 "updated_at REAL NOT NULL, PRIMARY KEY (plugin_id, key))")
    for i in range(3):
        conn.execute("INSERT INTO plugin_kv VALUES ('editor_py', 'k%d', 'v', 0)" % i)
    conn.execute("INSERT INTO plugin_kv VALUES ('other_plugin', 'x', 'v', 0)")
    conn.commit()
    conn.close()

    plan = engine.build_plan(app_dir)
    engine.prepare_switch(plan)
    inventory = engine.read_inventory(plan.deployment_id)
    kinds = [e["kind"] for e in inventory["entries"]]
    assert kinds.count("file") == 1 and kinds.count("config_overlay") == 1
    assert kinds.count("upload") == 1 and kinds.count("kv") == 1
    kv = next(e for e in inventory["entries"] if e["kind"] == "kv")
    assert kv["plugin_id"] == "editor_py" and kv["rows"] == 3  # 只记账归属行
    engine.close()


# ---------- 整组激活（§6.4 第 3 条） ----------
def test_activate_success_full_group(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan, candidate, result = install_app(engine, app_dir)

    assert isinstance(result, ActivationResult)
    assert result.deployment.status == "active" and result.deployment.revision == 1
    assert result.deployment.activated_at is not None
    assert engine.is_active(candidate.deployment_id)
    assert installed_revision(engine) == 1
    # 绑定与权限快照整组写入
    bindings = engine.store.list_bindings(candidate.deployment_id)
    assert bindings == [{"alias": "layout", "service": "flowerie.journal.layout",
                         "provider_component": "layout_ts",
                         "consumer_component": "editor_py", "major": 1}]
    assert engine.store.list_permissions(candidate.deployment_id) == {"editor_py": DEFAULT_EDITOR_PERMS}
    # 操作记录已收尾
    op = engine.store.latest_op(candidate.deployment_id, "activate")
    assert op["status"] == "done" and op["attempts"] == 1
    assert op["detail"]["data_version"] == 1
    engine.close()


def test_activate_upgrade_supersedes_old_revision(tmp_path):
    app_dir_v1 = make_app(tmp_path / "v1")
    engine = make_engine(tmp_path / "data")
    plan1, cand1, _ = install_app(engine, app_dir_v1)

    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"},
                          bindings=[{"consumer": "editor_py", "alias": "layout",
                                     "service": "flowerie.journal.layout", "major": 1,
                                     "provider": "layout_ts"}])
    active = engine.load_active(APP_ID)
    plan2 = engine.build_plan(app_dir_v2, active=active)
    assert [c.component for c in plan2.permissions.changed] == ["editor_py"]
    cand2 = engine.prepare_switch(plan2)
    assert cand2.revision == 2
    result2 = engine.activate(plan2, cand2)

    assert result2.deployment.revision == 2 and installed_revision(engine) == 2
    assert engine.is_active(cand2.deployment_id)
    assert not engine.is_active(cand1.deployment_id)  # 旧实例不再放行
    old = engine.store.get_deployment(cand1.deployment_id)
    assert old.status == "rolled_back" and old.superseded_at is not None
    assert result2.deployment.activated_at is not None
    engine.close()


def test_activate_interrupt_is_idempotent(tmp_path):
    """见模块 docstring：注入事务中途崩溃，断言无混合状态且重试幂等。"""
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)

    before_active = installed_revision(engine)
    before_status = engine.store.get_deployment(candidate.deployment_id).status

    txn = FaultyTxn(engine.store.connection(), fail_after=3)
    with pytest.raises(RuntimeError, match="mid-transaction"):
        engine.activate(plan, candidate, txn=txn)

    # 断言 1/2：活动修订与候选状态与激活前完全一致 —— 无混合状态
    assert installed_revision(engine) == before_active is None
    assert engine.store.get_deployment(candidate.deployment_id).status == before_status == "candidate"
    # 部分写入已被真实回滚：绑定/权限表为空
    assert engine.store.list_bindings(candidate.deployment_id) == []
    assert engine.store.list_permissions(candidate.deployment_id) == {}
    # 失败尝试记入 ops log（可重试）
    op = engine.store.latest_op(candidate.deployment_id, "activate")
    assert op["status"] == "failed"

    # 再次 activate：幂等且最终成功
    result = engine.activate(plan, candidate)
    assert result.deployment.status == "active" and result.deployment.revision == 1
    op = engine.store.latest_op(candidate.deployment_id, "activate")
    assert op["status"] == "done" and op["attempts"] == 2  # 重试有 attempts 计数
    engine.close()


def test_activate_already_active_is_idempotent(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan, candidate, _ = install_app(engine, app_dir)
    engine.note_outbound_message(candidate.deployment_id, channel="qq",
                                 target="group:1", message_id="m1")
    before = next(o for o in engine.store.list_ops(candidate.deployment_id)
                  if o["kind"] == "activate")
    again = engine.activate(plan, candidate)
    assert again.already_active is True
    assert installed_revision(engine) == 1  # 没有产生重复修订/混合状态
    ops = [o for o in engine.store.list_ops(candidate.deployment_id) if o["kind"] == "activate"]
    assert len(ops) == 1 and ops[0]["status"] == "done"
    # 幂等重试不清空 detail（已发消息记录保留）、不虚增 attempts、不改 reason
    assert ops[0]["op_id"] == before["op_id"]
    assert ops[0]["attempts"] == before["attempts"] == 1
    assert ops[0]["reason"] == before["reason"]
    assert ops[0]["detail"]["outbound_messages"][0]["message_id"] == "m1"
    assert again.op_id == before["op_id"]
    engine.close()


def test_activate_rejects_revision_regression(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    install_app(engine, app_dir)
    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"})
    plan2 = engine.build_plan(app_dir_v2, active=engine.load_active(APP_ID))
    cand2 = engine.prepare_switch(plan2)
    engine.activate(plan2, cand2)
    # 旧修订的迟到候选（模拟旧实例再次请求激活）
    stale_id = "deploy_stale00"
    stale = Deployment(stale_id, APP_ID, 1, "candidate",
                       {"editor_py": "1.0.0", "layout_ts": "1.3.2"})
    engine.store.save_deployment(stale)
    stale_plan = InstallPlan(app_id=APP_ID, app_dir=app_dir, deployment_id=stale_id,
                             component_versions=dict(stale.component_versions), bindings=[],
                             permissions=PermissionDiff(), permissions_snapshot={})
    with pytest.raises(AppDeployError, match="不高于活动修订"):
        engine.activate(stale_plan, stale)
    assert installed_revision(engine) == 2
    engine.close()


# ---------- 按数据情况回退（§6.4 第 4 条） ----------
def test_rollback_candidate_failure_restores_old_instance(tmp_path):
    app_dir_v1 = make_app(tmp_path / "v1")
    engine = make_engine(tmp_path / "data")
    plan1, cand1, _ = install_app(engine, app_dir_v1)

    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"})
    plan2 = engine.build_plan(app_dir_v2, active=engine.load_active(APP_ID))
    cand2 = engine.prepare_switch(plan2)

    # 候选握手失败 → 回退
    result = engine.rollback(cand2.deployment_id, reason="candidate handshake failed")

    assert isinstance(result, RollbackResult)
    assert result.rolled_back.status == "failed"
    assert result.rolled_back.failure_reason == "candidate handshake failed"
    assert result.restored is not None and result.restored.deployment_id == cand1.deployment_id
    assert engine.is_active(cand1.deployment_id)          # 旧实例恢复服务
    assert not engine.is_active(cand2.deployment_id)
    assert installed_revision(engine) == 1                # 活动修订未动
    op = engine.store.latest_op(cand2.deployment_id, "rollback")
    assert op["status"] == "done" and op["detail"]["restored_revision"] == 1
    engine.close()


def test_rollback_candidate_failure_first_install(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)
    result = engine.rollback(candidate.deployment_id, reason="health check failed")
    assert result.rolled_back.status == "failed" and result.restored is None
    assert installed_revision(engine) is None
    engine.close()


def test_rollback_active_data_compatible(tmp_path):
    app_dir_v1 = make_app(tmp_path / "v1")
    engine = make_engine(tmp_path / "data")
    plan1, cand1, _ = install_app(engine, app_dir_v1)
    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"})
    plan2 = engine.build_plan(app_dir_v2, active=engine.load_active(APP_ID))
    cand2 = engine.prepare_switch(plan2)
    engine.activate(plan2, cand2)
    assert installed_revision(engine) == 2

    # data_version 未变 → 旧代码能读当前数据，允许直接回退
    result = engine.rollback(cand2.deployment_id, reason="new editor misbehaves")
    assert result.restored.deployment_id == cand1.deployment_id
    assert result.restored.status == "active" and installed_revision(engine) == 1
    assert result.rolled_back.status == "rolled_back"
    assert result.data_downgrade is False
    assert engine.is_active(cand1.deployment_id) and not engine.is_active(cand2.deployment_id)
    op = engine.store.latest_op(cand2.deployment_id, "rollback")
    assert op["detail"]["data_downgrade"] is False
    engine.close()


def test_rollback_requires_data_downgrade_flag(tmp_path):
    app_dir_v1 = make_app(tmp_path / "v1")
    engine = make_engine(tmp_path / "data")
    install_app(engine, app_dir_v1)
    # 新版本把 data_version 写大（迁移了草稿存储格式）
    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"},
                          data_version=2)
    plan2 = engine.build_plan(app_dir_v2, active=engine.load_active(APP_ID))
    cand2 = engine.prepare_switch(plan2)
    engine.activate(plan2, cand2)
    assert engine.load_active(APP_ID).data_version == 2

    with pytest.raises(DataDowngradeError, match="旧代码无法读取当前数据"):
        engine.rollback(cand2.deployment_id, reason="rollback attempt")
    assert installed_revision(engine) == 2  # 未回退

    result = engine.rollback(cand2.deployment_id, reason="explicit downgrade approved",
                             allow_data_downgrade=True)
    assert result.data_downgrade is True
    assert installed_revision(engine) == 1
    op = engine.store.latest_op(cand2.deployment_id, "rollback")
    assert op["detail"]["data_downgrade"] is True  # 显式开关注记入操作记录
    assert op["reason"] == "explicit downgrade approved"
    engine.close()


def test_rollback_lists_affected_writes_and_never_resends(tmp_path):
    app_dir_v1 = make_app(tmp_path / "v1")
    engine = make_engine(tmp_path / "data")
    plan1, cand1, _ = install_app(engine, app_dir_v1)
    app_dir_v2 = make_app(tmp_path / "v2", versions={"editor_py": "1.0.1", "layout_ts": "1.3.2"})
    plan2 = engine.build_plan(app_dir_v2, active=engine.load_active(APP_ID))
    cand2 = engine.prepare_switch(plan2)
    engine.activate(plan2, cand2)

    # 已发到 QQ 的消息只记账（引擎无发送通道，永不自动重发）
    noted = engine.note_outbound_message(cand2.deployment_id, channel="qq", target="群 123",
                                         message_id="msg_1", note="发刊成功")
    assert noted is not None
    with pytest.raises(FrozenAppError):
        engine.gate(APP_ID, cand1.deployment_id)  # 旧实例动作被拒

    result = engine.rollback(cand2.deployment_id, reason="layout errors")
    messages = [w for w in result.affected_writes if w.kind == "message"]
    assert messages and messages[0].must_not_resend is True
    assert "msg_1" in messages[0].detail
    # 受影响的新写入清单来自 ops log + inventory（不导出真实数据）
    kinds = {w.kind for w in result.affected_writes}
    assert kinds >= {"op", "message"}
    # 引擎不存在任何发送/重发能力
    assert not hasattr(engine, "resend") and not hasattr(engine, "send")
    engine.close()


def test_affected_writes_include_inventory_entries(tmp_path):
    app_dir = make_app(tmp_path / "app")
    data_dir = tmp_path / "data"
    engine = make_engine(data_dir)
    storage = data_dir / "storage" / APP_ID
    storage.mkdir(parents=True)
    (storage / "drafts.json").write_text("[]")
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)  # inventory 记账 drafts.json
    result = engine.rollback(candidate.deployment_id, reason="health check failed")
    details = " ".join(w.detail for w in result.affected_writes)
    assert "drafts.json" in details  # 影响的写入清单来自 inventory（不导出真实数据）
    engine.close()


def test_rollback_refused_cases(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)
    # 候选失败回退一次（candidate → failed），重复回退被拒
    engine.rollback(candidate.deployment_id, reason="health check failed")
    with pytest.raises(AppDeployError, match="已终态"):
        engine.rollback(candidate.deployment_id, reason="again")
    with pytest.raises(AppDeployError, match="部署不存在"):
        engine.rollback("deploy_nope0000", reason="nope")
    # 唯一活动修订没有上一修订可回退
    engine.activate(plan, candidate)
    with pytest.raises(AppDeployError, match="没有可回退的上一修订"):
        engine.rollback(candidate.deployment_id, reason="nothing to restore")
    engine.close()


# ---------- 冻结状态机与在途计数 ----------
def test_freeze_and_gate(tmp_path):
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan, candidate, _ = install_app(engine, app_dir)

    assert not engine.is_frozen(APP_ID)
    engine.freeze_writes(APP_ID)
    assert engine.is_frozen(APP_ID)
    with pytest.raises(FrozenAppError, match="冻结"):
        engine.gate(APP_ID, candidate.deployment_id)  # 冻结期拒绝新写入
    engine.unfreeze(APP_ID)
    assert not engine.is_frozen(APP_ID)
    engine.gate(APP_ID, candidate.deployment_id)  # 活动修订放行
    with pytest.raises(FrozenAppError, match="不是活动修订"):
        engine.gate(APP_ID, "deploy_old0000")  # 旧实例迟到动作被拒
    engine.close()


def test_await_inflight_drains_or_times_out(tmp_path):
    engine = make_engine(tmp_path / "data")
    entered = threading.Event()
    release = threading.Event()

    def hold():
        with engine.inflight(APP_ID):
            entered.set()
            release.wait(5.0)

    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(2.0)
    assert engine.await_inflight(APP_ID, timeout=0.2) is False  # 在途未结束 → 超时
    release.set()
    thread.join(5.0)
    assert engine.await_inflight(APP_ID, timeout=2.0) is True  # 在途结束 → 放行
    engine.close()


def test_is_active_and_load_active_recovery_semantics(tmp_path):
    """重启恢复：只按已提交的活动记录恢复；候选/未提交不算。"""
    app_dir = make_app(tmp_path / "app")
    engine = make_engine(tmp_path / "data")
    plan = engine.build_plan(app_dir)
    candidate = engine.prepare_switch(plan)
    # 只有候选（未激活）：load_active 不返回，is_active 拒绝
    assert engine.load_active(APP_ID) is None
    assert not engine.is_active(candidate.deployment_id)
    engine.activate(plan, candidate)
    # 已提交活动记录：重新打开同一库（模拟重启）只看到 r1
    engine.close()
    engine2 = make_engine(tmp_path / "data")
    active = engine2.load_active(APP_ID)
    assert active is not None and active.revision == 1 and active.status == "active"
    engine2.close()
