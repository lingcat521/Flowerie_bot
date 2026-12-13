"""PluginManager.scan_directories 只读发现 API（app-migrate 登记缺口）。

覆盖：临时插件目录（正常 / 无 manifest / 坏 manifest）的清单正确性；扫描前后
settings.db plugins 表行数不变（只读证明）；与 discover() 结果的一致性。

不启用任何插件运行时，无子进程、无真网络。[FIXTURE]
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from src.plugins.manager import PluginManager, ScanResult
from src.repositories.settings_repository import SettingsRepository

GOOD_ID = "good_plugin"
GOOD_VERSION = "1.2.3"


class FakeConfig:
    PLUGIN_DIR = "./plugins"
    PLUGIN_PROTECTION = "normal"
    PLUGIN_MAX_COUNT = 100
    PLUGIN_URL_MAX_BYTES = 5242880
    PLUGIN_URL_TIMEOUT = 15
    PLUGIN_ZIP_MAX_UNZIPPED_BYTES = 52428800
    PLUGIN_ZIP_MAX_FILES = 200


def _write_manifest(dir_path, payload: dict) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / "manifest.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
async def env(tmp_path):
    """三个插件子目录：正常 / 无 manifest / 坏 manifest；外加一个散文件（非目录）。"""
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()

    _write_manifest(plugin_dir / GOOD_ID, {
        "id": GOOD_ID, "name": "Good Plugin", "version": GOOD_VERSION,
        "runtime": "python", "entry": "plugin.py", "api_version": "1",
        "permissions": [], "config": {},
    })
    # 无 manifest 的目录
    (plugin_dir / "no_manifest").mkdir()
    (plugin_dir / "no_manifest" / "readme.txt").write_text("not a plugin dir", encoding="utf-8")
    # 坏 manifest（缺必填字段 version）
    _write_manifest(plugin_dir / "broken_plugin", {
        "id": "broken_plugin", "name": "Broken", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": [],
    })
    # 插件目录根下的散文件（不是子目录，扫描必须忽略）
    (plugin_dir / "stray_file.json").write_text("{}", encoding="utf-8")

    repo = SettingsRepository(os.path.join(tmp_path, "settings.db"))
    config = FakeConfig()
    config.PLUGIN_DIR = str(plugin_dir)
    mgr = PluginManager(config, repo)
    yield mgr, repo, plugin_dir
    await mgr.shutdown()
    repo.close()


def _plugin_rows(db_path: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM plugins").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- 只读扫描清单


@pytest.mark.asyncio
async def test_scan_returns_full_manifest_inventory(env, tmp_path):
    mgr, _repo, plugin_dir = env
    db_path = os.path.join(str(tmp_path), "settings.db")

    before = _plugin_rows(db_path)
    results = mgr.scan_directories()
    after = _plugin_rows(db_path)

    # 只读：扫描前后 settings.db 的 plugins 表行数一致
    assert before == after == 0
    assert mgr.repository.list_plugins() == []

    by_id = {r.plugin_id: r for r in results}
    # 按目录名排序，且散文件被忽略
    assert [r.plugin_id for r in results] == ["broken_plugin", GOOD_ID, "no_manifest"]
    assert all(isinstance(r, ScanResult) for r in results)

    good = by_id[GOOD_ID]
    assert good.manifest_ok is True
    assert good.dir == str(plugin_dir / GOOD_ID)
    assert good.version == GOOD_VERSION
    assert good.runtime == "python"
    assert good.errors == []

    # 无 manifest：manifest 不可用、id 回落为目录名、错误清单说明原因
    missing = by_id["no_manifest"]
    assert missing.manifest_ok is False
    assert missing.version == "" and missing.runtime == ""
    assert missing.errors and any("manifest" in e for e in missing.errors)

    # 坏 manifest：manifest 不可用、错误清单含解析原因
    broken = by_id["broken_plugin"]
    assert broken.manifest_ok is False
    assert broken.errors and any("version" in e or "manifest" in e for e in broken.errors)


@pytest.mark.asyncio
async def test_scan_stays_readonly_across_calls(env, tmp_path):
    mgr, _repo, _plugin_dir = env
    db_path = os.path.join(str(tmp_path), "settings.db")

    for _ in range(3):
        mgr.scan_directories()
    assert _plugin_rows(db_path) == 0
    assert mgr.repository.list_plugins() == []


# ---------------------------------------------------------------- 与 discover() 一致性


@pytest.mark.asyncio
async def test_scan_agrees_with_discover(env, tmp_path):
    mgr, repo, _plugin_dir = env
    db_path = os.path.join(str(tmp_path), "settings.db")

    scanned = {r.plugin_id: r for r in mgr.scan_directories()}
    assert _plugin_rows(db_path) == 0  # scan 本身没写库

    discovered = mgr.discover()
    # 只有 manifest 合法的插件被注册（无 manifest / 坏 manifest 的目录不进注册表）
    assert discovered == [GOOD_ID]

    row = repo.get_plugin(GOOD_ID)
    assert row is not None
    row_manifest = json.loads(row["manifest_json"])
    # 两路径给出同一 id / version / runtime
    assert row_manifest["id"] == scanned[GOOD_ID].plugin_id == GOOD_ID
    assert row_manifest["version"] == scanned[GOOD_ID].version == GOOD_VERSION
    assert row_manifest["runtime"] == scanned[GOOD_ID].runtime == "python"

    # discover 之后再 scan：清单仍反映磁盘目录（3 个），而不是注册表行数
    again = mgr.scan_directories()
    assert [r.plugin_id for r in again] == ["broken_plugin", GOOD_ID, "no_manifest"]
    assert sum(1 for r in again if r.manifest_ok) == 1


@pytest.mark.asyncio
async def test_scan_empty_plugin_dir(env, tmp_path):
    """空插件目录：返回空清单、不抛崩、不写库。"""
    mgr, _repo, _plugin_dir = env
    empty = tmp_path / "empty-plugins"
    empty.mkdir()
    mgr.config.PLUGIN_DIR = str(empty)

    results = mgr.scan_directories()

    assert results == []
    assert _plugin_rows(os.path.join(str(tmp_path), "settings.db")) == 0
