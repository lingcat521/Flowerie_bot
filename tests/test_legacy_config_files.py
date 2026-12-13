"""Regression coverage for legacy configuration files read by startup, Web UI and migration."""
import os
import sqlite3
import tempfile
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from unittest.mock import patch

from src.config import Settings
from src.migration.from_2x import build_migration_plan
from src.repositories.env_store import EnvFileStore


class LegacyConfigFilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = self.root / ".env"
        self.env.write_bytes(BOM_UTF8 + b"BOT_QQ=12345\r\nDEEPSEEK_API_KEY=test\r\n")

    def test_settings_reads_first_key_after_bom(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(Settings(_env_file=self.env).BOT_QQ, 12345)

    def test_webui_edits_first_key_without_changing_file_format(self):
        store = EnvFileStore(str(self.env))
        store.update({"BOT_QQ": "67890"})
        self.assertEqual(store.read_values().get("BOT_QQ"), "67890")
        self.assertEqual(self.env.read_bytes(), BOM_UTF8 + b"BOT_QQ=67890\r\nDEEPSEEK_API_KEY=test\r\n")

    def test_migration_recognizes_first_key_after_bom(self):
        self.assertEqual(build_migration_plan(self.root).bot_qq, "12345")

    def test_migration_reads_database_with_hash_in_directory_name(self):
        archive = self.root / "Flowerie #2"
        archive.mkdir()
        db_path = archive / "settings.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE app_config (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO app_config VALUES ('BOT_QQ', '67890')")
            conn.commit()
        finally:
            conn.close()
        self.env.write_text('SETTINGS_DB_PATH="Flowerie #2/settings.db"\n', encoding="utf-8")
        before = db_path.read_bytes()
        self.assertEqual(build_migration_plan(self.root).bot_qq, "67890")
        self.assertEqual(db_path.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), {self.env, archive})
