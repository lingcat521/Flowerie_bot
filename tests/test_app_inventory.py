"""迁移盘点器测试：src/plugins/app_inventory.py。

覆盖契约（§6.4「从 2.x 迁移」）：

* 盘点字段齐全（manifest 摘要 / data/ 树 / KV 行数与键名 / webui 三分类 / state / source）；
* KV 脱敏：导出物只含键名与计数，绝不含值；
* 文件指纹：sha256 稳定；导出物不含文件内容；
* 来源三态：release_package / unknown / mixed；
* state 三态：kept / unmanaged / unknown_source；
* 恢复点可回读、文件名规范、路径回填；
* **只读不变式**：盘点 + 导出前后，被盘点目录的 mtime 与字节内容不变；
* errors 通道：settings.db 缺失 / 损坏 / 坏 SQLite 不崩溃，errors 有记录且盘点继续。

夹具说明（[FIXTURE]）：三个插件目录 + 与 settings_repository.py 同结构的假库
（``plugins`` / ``plugin_kv`` 表，DDL 照抄）+ webui 假文件。无真机、无网络。
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from src.plugins.app_inventory import (
    InventoryResult,
    PluginInventoryEntry,
    build_inventory,
    export_restore_point,
)

STORAGE_VALUE = "SUPER-SECRET-KV-VALUE-1234567890"
DATA_FILE_BODY = "PLAIN-FILE-CONTENT-BODY-MARKER"


# ---------- 夹具 ----------


def _manifest(pid: str, *, runtime: str = "python", web_ui: dict | None = None) -> dict:
    m = {
        "id": pid,
        "name": pid.upper(),
        "version": "1.0.0",
        "runtime": runtime,
        "entry": "main.py",
        "api_version": "1",
        "permissions": ["storage", "web_ui"],
    }
    if web_ui is not None:
        m["web_ui"] = web_ui
    return m


def _write(root: Path, rel: str, body: str | bytes) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        p.write_bytes(body)
    else:
        p.write_text(body, encoding="utf-8")
    return p


@pytest.fixture()
def site(tmp_path: Path) -> dict:
    """临时工地：plugins/ + settings.db + webui/（webui_root 就是 plugins/，同线上布局）。"""
    plugins = tmp_path / "plugins"
    webui = tmp_path / "plugins"
    db = tmp_path / "data" / "settings.db"
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    # alpha：正常插件 —— data/storage/ + config.json + 自建文件 + webui（发布资源 + 上传 + 游离）
    alpha = plugins / "alpha"
    _write(alpha, "manifest.json", json.dumps(_manifest("alpha", web_ui={
        "entry": "webui_page",
        "static": "static",
        "pages": [{"id": "home", "title": "Home", "file": "index.html"}],
    })))
    _write(alpha, "main.py", "# alpha")
    _write(alpha, "data/storage/k1.json", json.dumps({"v": 1}))
    _write(alpha, "data/storage/k2.json", json.dumps({"v": 2}))
    _write(alpha, "data/config.json", json.dumps({"k": "v"}))
    _write(alpha, "data/logs/other.log", "line\n")
    _write(alpha, "webui/index.html", "<html>page</html>")
    _write(alpha, "webui/static/style.css", "body{}")
    _write(alpha, "webui/uploaded.txt", "helloupload")
    _write(alpha, "webui/strange.bin", b"\x00\x01\x02")  # 不符合上传扩展名 → unknown

    # beta：发布包（有清单，全部命中）
    beta = plugins / "beta"
    _write(beta, "manifest.json", json.dumps(_manifest("beta")))
    _write(beta, "main.py", "# beta")
    _write(beta, "release.json", json.dumps({"files": ["manifest.json", "main.py"]}))

    # gamma：混合来源（清单只命中一部分）
    gamma = plugins / "gamma"
    _write(gamma, "manifest.json", json.dumps(_manifest("gamma")))
    _write(gamma, "main.py", "# gamma")
    _write(gamma, "extra.txt", "orphan")
    _write(gamma, "checksums.sha256", "abcdef0123456789  main.py\n")

    # delta：无 manifest（身份不明）
    delta = plugins / "delta"
    _write(delta, "junk.txt", "junk")

    # 假 settings.db：DDL 照抄 src/repositories/settings_repository.py
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS plugins (
            id TEXT PRIMARY KEY,
            manifest_json TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            approved_permissions TEXT NOT NULL DEFAULT '',
            protection TEXT NOT NULL DEFAULT 'normal',
            status TEXT NOT NULL DEFAULT 'discovered',
            install_source TEXT NOT NULL DEFAULT '',
            installed_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS plugin_kv (
            plugin_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (plugin_id, key)
        );
        """
    )
    conn.execute(
        "INSERT INTO plugins (id, manifest_json, enabled, approved_permissions, protection,"
        " status, install_source, installed_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        ("alpha", json.dumps(_manifest("alpha")), 1, "storage,web_ui", "normal",
         "running", "local", time.time(), time.time()),
    )
    conn.execute(
        "INSERT INTO plugins (id, manifest_json, enabled, approved_permissions, protection,"
        " status, install_source, installed_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        ("beta", json.dumps(_manifest("beta")), 0, "", "normal",
         "discovered", "local", time.time(), time.time()),
    )
    # gamma 故意不入注册表（unmanaged）；delta 无 manifest（unknown_source）
    for i in range(7):
        conn.execute(
            "INSERT INTO plugin_kv (plugin_id, key, value, updated_at) VALUES (?,?,?,?)",
            ("alpha", f"key{i:02d}", f"{STORAGE_VALUE}-{i}", time.time()),
        )
    conn.execute(
        "INSERT INTO plugin_kv (plugin_id, key, value, updated_at) VALUES (?,?,?,?)",
        ("gamma", "g1", "gamma-value", time.time()),
    )
    conn.commit()
    conn.close()
    return {"root": tmp_path, "plugins": plugins, "webui": webui, "db": db}


def _build(site: dict) -> InventoryResult:
    return build_inventory(Path(site["plugins"]), Path(site["db"]), Path(site["webui"]))


def _by_id(result: InventoryResult) -> dict[str, PluginInventoryEntry]:
    return {e.plugin_id: e for e in result.plugins}


# ---------- 1. 盘点字段齐全 ----------


def test_inventory_fields_complete(site: dict):
    result = _build(site)
    assert not result.errors, f"unexpected errors: {result.errors}"
    assert result.generated_at > 0
    assert {e.plugin_id for e in result.plugins} == {"alpha", "beta", "gamma", "delta"}

    alpha = _by_id(result)["alpha"]
    assert alpha.dir == "plugins/alpha"  # 相对仓库根（plugin_root.parent）
    assert alpha.manifest is not None
    assert alpha.manifest.name == "ALPHA"
    assert alpha.manifest.version == "1.0.0"
    assert alpha.manifest.runtime == "python"
    assert alpha.manifest.permissions == ["storage", "web_ui"]
    assert alpha.manifest.enabled is True
    assert alpha.approved_permissions == ["storage", "web_ui"]
    assert alpha.registry_status == "running"

    rels = {d.rel_path for d in alpha.data_files}
    assert rels == {
        "data/storage/k1.json", "data/storage/k2.json",
        "data/config.json", "data/logs/other.log",
    }
    cfg = next(d for d in alpha.data_files if d.rel_path == "data/config.json")
    assert cfg.size > 0
    assert len(cfg.sha256) == 64 and all(c in "0123456789abcdef" for c in cfg.sha256)
    assert alpha.kv_rows == 7


# ---------- 2. KV 行数 / 键名脱敏 ----------


def test_kv_rows_and_sample_keys_sanitized(site: dict):
    result = _build(site)
    alpha = _by_id(result)["alpha"]
    assert alpha.kv_rows == 7
    # 脱敏：≤5 个键名、按序、只是键名
    assert len(alpha.kv_sample_keys) == 5
    assert alpha.kv_sample_keys == ["key00", "key01", "key02", "key03", "key04"]
    entry_json = json.dumps(asdict(alpha))
    assert STORAGE_VALUE not in entry_json
    assert "value" not in {k for k in alpha.kv_sample_keys}

    # 未入注册表但目录在（gamma）：KV 仍在（plugin_kv 按 plugin_id 命名空间）
    gamma = _by_id(result)["gamma"]
    assert gamma.kv_rows == 1
    assert gamma.kv_sample_keys == ["g1"]


# ---------- 3. 导出物不含 KV 值 / 不含文件内容 ----------


def test_export_contains_no_kv_values(site: dict, tmp_path: Path):
    result = _build(site)
    out = export_restore_point(result, tmp_path / "out")
    text = out.read_text(encoding="utf-8")
    assert STORAGE_VALUE not in text
    assert "gamma-value" not in text
    assert DATA_FILE_BODY not in text
    assert "<html>page</html>" not in text
    payload = json.loads(text)
    assert payload["sanitization"]
    keys_blob = json.dumps(payload["plugins"])
    assert "key00" in keys_blob  # 键名保留
    alpha_entry = next(p for p in payload["plugins"] if p["plugin_id"] == "alpha")
    assert "value" not in alpha_entry  # 恢复点不含原始 value 字段
    assert alpha_entry["kv_sample_keys"] == ["key00", "key01", "key02", "key03", "key04"]
    assert STORAGE_VALUE not in json.dumps(alpha_entry)
    for entry in payload["plugins"]:
        assert "value" not in entry
        assert "approved_permissions" in entry, "已批准权限快照必须随恢复点导出"


# ---------- 4. sha256 稳定 ----------


def test_sha256_stable(site: dict):
    first = _build(site)
    time.sleep(0.01)
    second = _build(site)
    a = _by_id(first)["alpha"]
    b = _by_id(second)["alpha"]
    assert [d.sha256 for d in a.data_files] == [d.sha256 for d in b.data_files]
    assert [w.sha256 for w in a.webui_assets] == [w.sha256 for w in b.webui_assets]


# ---------- 5. 来源三态 ----------


def test_source_release_unknown_mixed(site: dict):
    result = _build(site)
    by = _by_id(result)
    assert by["beta"].source == "release_package"
    assert by["gamma"].source == "mixed"
    assert "extra.txt" in by["gamma"].notes[0]
    # alpha 无发布清单 → 来源不明
    assert by["alpha"].source == "unknown"
    assert any("随原目录完整保留" in n for n in by["alpha"].notes)


def test_source_zero_match_is_unknown(tmp_path: Path):
    plugins = tmp_path / "plugins"
    _write(plugins / "omega", "manifest.json", json.dumps(_manifest("omega")))
    _write(plugins / "omega", "main.py", "# omega")
    # 清单里的文件一个都不存在
    _write(plugins / "omega", "release.json", json.dumps({"files": ["gone.py"]}))
    (tmp_path / "settings.db").write_bytes(b"")  # 空占位
    result = build_inventory(plugins, tmp_path / "settings.db", plugins)
    omega = _by_id(result)["omega"]
    assert omega.source == "unknown"
    assert any("无任何文件匹配" in n for n in omega.notes)


# ---------- 6. state 三态 ----------


def test_states_kept_unmanaged_unknown_source(site: dict):
    result = _build(site)
    by = _by_id(result)
    assert by["alpha"].state == "kept"          # 注册表有行：保留原路径/启用/已批准权限
    assert by["gamma"].state == "unmanaged"     # 有 manifest、无注册行
    delta = by["delta"]                          # 无 manifest：身份不明
    assert delta.state == "unknown_source"
    assert delta.plugin_id == "delta"            # 退化为目录名
    assert delta.manifest is None
    assert any("随原路径完整保留" in n for n in delta.notes)


def test_disabled_flag_read_from_registry(tmp_path: Path):
    plugins = tmp_path / "plugins"
    _write(plugins / "beta", "manifest.json", json.dumps(_manifest("beta")))
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE plugins (id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 0, approved_permissions TEXT NOT NULL DEFAULT '',"
        " protection TEXT NOT NULL DEFAULT 'normal', status TEXT NOT NULL DEFAULT 'discovered',"
        " install_source TEXT NOT NULL DEFAULT '', installed_at REAL NOT NULL,"
        " updated_at REAL NOT NULL);"
        "CREATE TABLE plugin_kv (plugin_id TEXT NOT NULL, key TEXT NOT NULL,"
        " value TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (plugin_id, key));"
    )
    conn.execute(
        "INSERT INTO plugins (id, manifest_json, enabled, approved_permissions, protection,"
        " status, install_source, installed_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("beta", "{}", 0, "", "normal", "discovered", "", time.time(), time.time()),
    )
    conn.commit()
    conn.close()
    result = build_inventory(plugins, db, plugins)
    beta = _by_id(result)["beta"]
    assert beta.state == "kept"
    assert beta.manifest is not None and beta.manifest.enabled is False


def test_legacy_registry_without_status_preserves_state_and_permissions(tmp_path: Path):
    """Early 2.x plugin rows predate status/protection/install_source columns."""
    plugins = tmp_path / "plugins"
    _write(plugins / "legacy", "manifest.json", json.dumps(_manifest("legacy")))
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE plugins (id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 0, approved_permissions TEXT NOT NULL DEFAULT '',"
        " installed_at REAL NOT NULL, updated_at REAL NOT NULL);"
        "CREATE TABLE plugin_kv (plugin_id TEXT NOT NULL, key TEXT NOT NULL,"
        " value TEXT NOT NULL, PRIMARY KEY (plugin_id, key));"
    )
    conn.execute(
        "INSERT INTO plugins VALUES (?,?,?,?,?,?)",
        ("legacy", "{}", 1, "storage,web_ui", time.time(), time.time()),
    )
    conn.commit()
    conn.close()

    result = build_inventory(plugins, db, plugins)
    legacy = _by_id(result)["legacy"]
    assert legacy.state == "kept"
    assert legacy.manifest is not None and legacy.manifest.enabled is True
    assert legacy.approved_permissions == ["storage", "web_ui"]
    assert legacy.registry_status == "discovered"
    assert not any("plugins 注册表失败" in error for error in result.errors)


# ---------- 7. webui 三分类 ----------


def test_webui_asset_categories(site: dict):
    result = _build(site)
    assets = {a.rel_path: a for a in _by_id(result)["alpha"].webui_assets}
    assert assets["index.html"].category == "release"   # manifest 声明的页面
    assert assets["static/style.css"].category == "release"  # web_ui.static 资源
    assert assets["uploaded.txt"].category == "upload"  # 符合上传规则
    assert assets["strange.bin"].category == "unknown"  # 游离文件
    assert assets["uploaded.txt"].size == len("helloupload")


# ---------- 8. 恢复点回读 ----------


def test_restore_point_roundtrip(site: dict, tmp_path: Path):
    result = _build(site)
    out = export_restore_point(result, tmp_path / "out")
    assert out.name.startswith("restore_point_") and out.suffix == ".json"
    assert result.restore_point_path == str(out)

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert {p["plugin_id"] for p in payload["plugins"]} == {
        "alpha", "beta", "gamma", "delta",
    }
    alpha = next(p for p in payload["plugins"] if p["plugin_id"] == "alpha")
    assert alpha["kv_rows"] == 7
    assert alpha["manifest"]["enabled"] is True
    assert alpha["approved_permissions"] == ["storage", "web_ui"]
    assert len(alpha["data_files"]) == 4
    # 回读出的条目与 dataclass 一致（asdict 结构）
    assert alpha == asdict(_by_id(result)["alpha"])


# ---------- 9. 只读不变式 ----------


def test_inventory_is_readonly(site: dict, tmp_path: Path):
    """盘点 + 导出前后：被盘点目录树的 (path, mtime_ns, bytes) 完全不变。"""
    plugins = Path(site["plugins"])
    db = Path(site["db"])

    def snapshot(root: Path):
        snap = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                snap[str(p.relative_to(root))] = (p.stat().st_mtime_ns, p.read_bytes())
        return snap

    before_plugins = snapshot(plugins)
    before_db = (db.stat().st_mtime_ns, db.read_bytes())

    result = _build(site)
    result.generated_at = 1700000000.0
    export_restore_point(result, tmp_path / "out")
    # 再跑一遍（含导出）确保幂等只读（注入不同时间，避免同秒文件名碰撞干扰断言）
    result2 = _build(site)
    result2.generated_at = 1700000001.0
    export_restore_point(result2, tmp_path / "out")

    assert snapshot(plugins) == before_plugins
    assert (db.stat().st_mtime_ns, db.read_bytes()) == before_db
    # 恢复点落在 out_dir，不落在被盘点目录里
    assert not (plugins / "restore_point_").exists()
    assert result2.restore_point_path != result.restore_point_path
    assert Path(result.restore_point_path).parent == tmp_path / "out"
    assert Path(result2.restore_point_path).parent == tmp_path / "out"


def test_restore_point_same_timestamp_exports_do_not_overwrite(tmp_path):
    """同秒导出的两份恢复点必须各有独立路径，不能静默覆盖前一份快照。"""
    out_dir = tmp_path / "out"
    first = InventoryResult(plugins=[], generated_at=1700000000.25)
    second = InventoryResult(plugins=[], generated_at=1700000000.75)
    p1 = export_restore_point(first, out_dir)
    p2 = export_restore_point(second, out_dir)
    assert p1 != p2, "同一秒内的两次导出发生路径碰撞/覆盖"
    assert p1.exists() and p2.exists()
    assert {p.name for p in out_dir.glob("restore_point_*.json")} == {p1.name, p2.name}


# ---------- 10. errors 通道 ----------


def test_missing_settings_db_records_error(tmp_path: Path):
    plugins = tmp_path / "plugins"
    _write(plugins / "beta", "manifest.json", json.dumps(_manifest("beta")))
    result = build_inventory(plugins, tmp_path / "nope.db", plugins)
    assert any("settings.db 不存在" in e for e in result.errors)
    assert _by_id(result)["beta"].state == "unmanaged"
    assert _by_id(result)["beta"].kv_rows == 0


def test_corrupt_settings_db_does_not_crash(tmp_path: Path):
    plugins = tmp_path / "plugins"
    _write(plugins / "alpha", "manifest.json", json.dumps(_manifest("alpha")))
    db = tmp_path / "settings.db"
    db.write_bytes(b"this is not a sqlite database at all \x00\x01\x02")
    result = build_inventory(plugins, db, plugins)
    assert result.errors, "坏库必须进 errors 通道"
    assert not result.plugins[0].kv_rows == -1  # 有意义的默认（0）
    assert result.plugins[0].kv_rows == 0
    # 盘点不崩、目录仍在
    assert (plugins / "alpha" / "manifest.json").is_file()


def test_kv_table_missing_still_works(tmp_path: Path):
    """settings.db 存在但只有 plugins 表（无 plugin_kv）：errors 记录、盘点继续。"""
    plugins = tmp_path / "plugins"
    _write(plugins / "alpha", "manifest.json", json.dumps(_manifest("alpha")))
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE plugins (id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 0, approved_permissions TEXT NOT NULL DEFAULT '',"
        " protection TEXT NOT NULL DEFAULT 'normal', status TEXT NOT NULL DEFAULT 'discovered',"
        " install_source TEXT NOT NULL DEFAULT '', installed_at REAL NOT NULL,"
        " updated_at REAL NOT NULL);"
    )
    conn.execute(
        "INSERT INTO plugins (id, manifest_json, enabled, approved_permissions, protection,"
        " status, install_source, installed_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("alpha", "{}", 1, "storage", "normal", "running", "", time.time(), time.time()),
    )
    conn.commit()
    conn.close()
    result = build_inventory(plugins, db, plugins)
    assert any("plugin_kv" in e for e in result.errors)
    alpha = _by_id(result)["alpha"]
    assert alpha.state == "kept"
    assert alpha.kv_rows == 0


def test_unreadable_data_file_recorded(tmp_path: Path):
    plugins = tmp_path / "plugins"
    _write(plugins / "alpha", "manifest.json", json.dumps(_manifest("alpha")))
    _write(plugins / "alpha", "data/storage/k.json", DATA_FILE_BODY)
    bad = plugins / "alpha" / "data" / "broken.json"
    _write(bad.parent, "broken.json", "x")
    bad.chmod(0o000)
    result = build_inventory(plugins, tmp_path / "nope.db", plugins)
    try:
        assert any("broken.json" in e for e in result.errors)
        assert all(d.rel_path != "data/broken.json" for d in _by_id(result)["alpha"].data_files)
    finally:
        bad.chmod(0o644)


# ---------- 11. 空目录 / 边界 ----------


def test_missing_plugin_root_records_error(tmp_path: Path):
    result = build_inventory(tmp_path / "empty_plugins", tmp_path / "nope.db", tmp_path)
    assert any("插件根目录不存在" in e for e in result.errors)
    assert result.plugins == []


def test_release_checksums_format(tmp_path: Path):
    """sha256sum 风格清单（每行 '<hash>  <filename>'）能被解析。"""
    plugins = tmp_path / "plugins"
    _write(plugins / "beta", "manifest.json", json.dumps(_manifest("beta")))
    _write(plugins / "beta", "main.py", "# beta")
    _write(plugins / "beta", "SHA256SUMS", "a" * 64 + "  manifest.json\n" + "b" * 64 + "  main.py\n")
    result = build_inventory(plugins, tmp_path / "nope.db", plugins)
    assert _by_id(result)["beta"].source == "release_package"


def test_export_after_error_state(tmp_path: Path):
    """即使 errors 非空，恢复点也能导出并携带 errors。"""
    result = InventoryResult(plugins=[], generated_at=time.time(),
                             errors=["settings.db 不存在：x"])
    out = export_restore_point(result, tmp_path / "out")
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["errors"] == ["settings.db 不存在：x"]
    assert payload["plugins"] == []
