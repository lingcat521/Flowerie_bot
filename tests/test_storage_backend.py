"""存储后端：默认 SQLite 选择逻辑 + 迁移工具（安全失败语义）。

PG 实现需真实 postgres（CI service 覆盖）；此处验证配置校验分支与迁移工具
对源库缺失表=跳过 / 源库不动（sqlite 侧可本地验证，含注入的假 PG 连接行为验证）。
"""
import sqlite3

import pytest

from src.config import Settings, validate_config
from src.services.storage_migrate import _migrate_with_rollback, _read_sqlite_rows


def _settings(**overrides):
    """构造不依赖本机 .env/环境变量的最小合法 Settings（CI 无凭据环境也能跑）。"""
    values = {
        "DEEPSEEK_API_KEY": "sk-test-backend-0001",
        "BOT_QQ": 10001,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _make_db(tmp_path):
    db = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE memory (note_id INTEGER PRIMARY KEY, user_id INTEGER, "
        "group_id INTEGER, text TEXT)")
    conn.execute("INSERT INTO memory (note_id, user_id, group_id, text) "
                 "VALUES (1, 7, 1, 'hello')")
    conn.commit()
    conn.close()
    return db


def test_backend_default_is_sqlite():
    cfg = _settings()
    assert cfg.STORAGE_BACKEND == "sqlite"
    assert cfg.DATABASE_URL == ""
    validate_config(cfg)  # 默认值合法


def test_validate_postgres_requires_url():
    validate_config(_settings(STORAGE_BACKEND="postgres",
                              DATABASE_URL="postgres://x@y/z"))
    with pytest.raises(ValueError, match="DATABASE_URL"):
        validate_config(_settings(STORAGE_BACKEND="postgres", DATABASE_URL=""))
    with pytest.raises(ValueError, match="仅支持"):
        validate_config(_settings(STORAGE_BACKEND="mysql", DATABASE_URL=""))


def test_read_sqlite_rows_distinguishes_missing_table_and_bad_source(tmp_path):
    db = _make_db(tmp_path)
    assert _read_sqlite_rows(str(db), "no_such_table") is None
    rows = _read_sqlite_rows(str(db), "memory")
    assert rows is not None and len(rows) == 1 and rows[0]["text"] == "hello"
    with pytest.raises(sqlite3.OperationalError):
        _read_sqlite_rows(str(tmp_path / "missing.db"), "memory")


def test_migrate_missing_table_skips_without_pg(tmp_path):
    db = _make_db(tmp_path)
    res = _migrate_with_rollback(str(db), "postgres://x@y/z", "no_such_table", "note_id", None)
    assert res == {"copied": 0, "skipped": True}


class _FakeCursor:
    def __init__(self, log, fail=False):
        self.log = log
        self.fail = fail
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        if self.fail:
            raise RuntimeError("pg insert failed")
        self.log.append((sql, list(params or [])))
        self.rowcount = 1


class _FakePG:
    def __init__(self, fail=False):
        self.log = []
        self.fail = fail

    def cursor(self):
        return _FakeCursor(self.log, fail=self.fail)


def test_migrate_existing_table_copies_with_conflict_do_nothing(tmp_path):
    db = _make_db(tmp_path)
    fake = _FakePG()
    res = _migrate_with_rollback(str(db), "postgres://x@y/z", "memory", "note_id", None, pg=fake)
    assert res == {"copied": 1}
    assert len(fake.log) == 1
    sql, params = fake.log[0]
    assert "INSERT INTO memory" in sql and "ON CONFLICT (note_id) DO NOTHING" in sql
    assert params == [1, 7, 1, "hello"]


def test_migrate_failure_leaves_sqlite_source_untouched(tmp_path):
    db = _make_db(tmp_path)
    fake = _FakePG(fail=True)
    with pytest.raises(RuntimeError, match="pg insert failed"):
        _migrate_with_rollback(str(db), "postgres://x@y/z", "memory", "note_id", None, pg=fake)
    rows = _read_sqlite_rows(str(db), "memory")
    assert rows is not None and len(rows) == 1 and rows[0]["text"] == "hello"
