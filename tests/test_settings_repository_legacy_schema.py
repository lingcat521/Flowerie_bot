"""Regression coverage for in-place upgrades of early 2.x settings.db files."""

import sqlite3

from src.repositories.settings_repository import SettingsRepository


def test_repository_adds_new_columns_without_losing_legacy_rows(tmp_path):
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE personas (id TEXT PRIMARY KEY, name TEXT NOT NULL);"
        "CREATE TABLE plugins (id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,"
        " enabled INTEGER NOT NULL DEFAULT 0, approved_permissions TEXT NOT NULL DEFAULT '');"
        "CREATE TABLE plugin_kv (plugin_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,"
        " PRIMARY KEY (plugin_id, key));"
        "INSERT INTO personas VALUES ('legacy-persona', '旧人格');"
        "INSERT INTO plugins VALUES ('legacy-plugin', '{}', 1, 'storage,web_ui');"
        "INSERT INTO plugin_kv VALUES ('legacy-plugin', 'counter', '7');"
    )
    conn.commit()
    conn.close()

    repo = SettingsRepository(str(db))
    try:
        persona = repo.get_persona("legacy-persona")
        assert persona is not None
        assert persona["name"] == "旧人格"
        assert persona["builtin"] == 0
        assert persona["system_prompt"] == ""

        plugin = repo.get_plugin("legacy-plugin")
        assert plugin is not None
        assert plugin["enabled"] == 1
        assert plugin["approved_permissions"] == "storage,web_ui"
        assert plugin["status"] == "discovered"
        assert plugin["protection"] == "normal"
        assert repo.get_plugin_kv("legacy-plugin", "counter") == "7"

        # A second startup must be idempotent and keep all upgraded values.
        repo.close()
        repo = SettingsRepository(str(db))
        assert repo.get_plugin("legacy-plugin")["approved_permissions"] == "storage,web_ui"
        assert repo.get_persona("legacy-persona")["name"] == "旧人格"
    finally:
        repo.close()
