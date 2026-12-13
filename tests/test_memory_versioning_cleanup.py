"""Retention/version-chain regression tests; real SQLite, no external services."""
from datetime import datetime, timezone

import pytest

from src.services.memory_manager import MemoryManager


def stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


@pytest.mark.asyncio
async def test_versions_context_and_exact_equality(tmp_path):
    manager = MemoryManager(str(tmp_path / 'memory.db'))
    try:
        for text in ['喜欢咖啡', '讨厌咖啡', '喜欢咖啡']:
            await manager.append_memory_text(1, 10, text)
        rows = manager.list_attribute_history(1, 10, '咖啡')
        assert len(rows) == 3
        assert sum(r.status == 'current' for r in rows) == 1
        assert '讨厌咖啡' not in manager.get_memory_context(1, 10)
        await manager.append_memory_text(1, 10, '喜欢咖啡')
        assert len(manager.list_attribute_history(1, 10, '咖啡')) == 3
        await manager.append_memory_text(2, 10, '讨厌咖啡')
        assert '讨厌咖啡' in manager.get_memory_context(2, 10)
        assert '讨厌咖啡' not in manager.get_memory_context(1, 10)
    finally:
        manager.close()


@pytest.mark.parametrize('period,before,after', [
    ('daily', '2026-12-06T02:59', '2026-12-06T03:00'),
    ('monthly', '2026-12-31T23:59', '2027-01-01T03:00'),
    ('yearly', '2026-12-31T23:59', '2027-01-01T03:00'),
])
@pytest.mark.asyncio
async def test_cleanup_slots_isolation_and_restart(tmp_path, period, before, after):
    from src.repositories.base import MemoryNote
    path = str(tmp_path / 'memory.db')
    options = dict(enabled=False, max_notes=4, keep=2, period=period, time='03:00')
    manager = MemoryManager(path, cleanup_settings=lambda: options)
    for uid, gid in [(1, 10), (2, 10), (1, 20)]:
        for i in range(5):
            manager.repository.insert_note(MemoryNote(user_id=uid, group_id=gid,
                text=str(i), created_at=i, status='expired' if i < 3 else 'current'))
    manager.repository.commit()
    assert manager.cleanup(1, 10, stamp(after)) == 0
    options['enabled'] = True
    assert manager.cleanup(1, 10, stamp(before)) == 0
    assert manager.cleanup(1, 10, stamp(after)) == 3
    assert {r.text for r in manager.repository.list_notes(1, 10)} == {'3', '4'}
    assert manager.repository.count_notes(2, 10) == 5
    assert manager.repository.count_notes(1, 20) == 5
    manager.close()
    manager = MemoryManager(path, cleanup_settings=lambda: options)
    try:
        for i in range(5, 8):
            manager.repository.insert_note(MemoryNote(user_id=1, group_id=10, text=str(i)))
        assert manager.cleanup(1, 10, stamp(after)) == 0
        assert '__flowerie_cleanup_slot__' not in manager.get_memory_context(1, 10)
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_invalid_retention_cannot_break_write_or_delete_notes(tmp_path):
    options = dict(enabled=True, max_notes=1, keep=5)
    manager = MemoryManager(str(tmp_path / 'memory.db'), cleanup_settings=lambda: options)
    try:
        await manager.append_memory_text(1, 10, '喜欢咖啡')
        assert manager.repository.count_notes(1, 10) == 1
        with pytest.raises(ValueError):
            await manager.update_memory(1, 10, '__flowerie_cleanup_slot__', 'overwrite')
    finally:
        manager.close()


def test_legacy_schema_upgrade_twice_preserves_notes_and_kv(tmp_path):
    import sqlite3

    path = str(tmp_path / 'legacy.db')
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            CREATE TABLE memory (user_id INTEGER, group_id INTEGER,
              note_id INTEGER PRIMARY KEY, text TEXT, source_user INTEGER,
              source_group INTEGER, source_message_id INTEGER, created_at REAL,
              confidence TEXT);
            INSERT INTO memory VALUES (1, 10, 1, 'legacy note', NULL, NULL, NULL, 1, 'model');
            CREATE TABLE memory_kv (user_id INTEGER, group_id INTEGER,
              key TEXT, value TEXT, PRIMARY KEY(user_id, group_id, key));
            INSERT INTO memory_kv VALUES(1, 10, 'city', 'old');
        ''')
    for _ in range(2):
        manager = MemoryManager(path)
        try:
            note, = manager.repository.list_current_notes(1, 10)
            assert note.text == 'legacy note'
            assert note.status == 'current'
            assert dict(manager.repository.kv_list(1, 10))['city'] == 'old'
        finally:
            manager.close()


def test_retention_rolls_back_partial_delete(tmp_path):
    import sqlite3

    from src.repositories.base import MemoryNote

    manager = MemoryManager(str(tmp_path/'rollback.db'), cleanup_settings=lambda:dict(enabled=True,max_notes=4,keep=1,period='daily'))
    try:
        for i in range(4):
            manager.repository.insert_note(MemoryNote(user_id=1,group_id=10,text=str(i),status='expired'))
        manager.repository.commit()
        manager.repository._conn.executescript('''CREATE TRIGGER fail_delete BEFORE DELETE ON memory
            WHEN OLD.text='1' BEGIN SELECT RAISE(ABORT,'injected failure'); END;''')
        with pytest.raises(sqlite3.IntegrityError):
            manager.cleanup(1,10,stamp('2026-12-06T04:00'))
        assert manager.repository.count_notes(1,10)==4
        assert dict(manager.repository.kv_list(1,10)).get('__flowerie_cleanup_slot__') is None
    finally:
        manager.close()


def test_two_connections_clean_same_slot_only_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from src.repositories.base import MemoryNote

    path = str(tmp_path/'parallel.db')
    options = dict(enabled=True,max_notes=4,keep=2,period='daily')
    managers = [MemoryManager(path,cleanup_settings=lambda:options) for _ in range(2)]
    try:
        for i in range(6):
            managers[0].repository.insert_note(MemoryNote(user_id=1,group_id=10,text=str(i)))
        managers[0].repository.commit()
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(m.cleanup,1,10,stamp('2026-12-06T04:00')) for m in managers]
            assert sorted(f.result() for f in futures) == [0,4]
        assert managers[0].repository.count_notes(1,10)==2
    finally:
        for m in managers:
            m.close()


@pytest.fixture(params=["sqlite", "postgres"])
def kv_repository(request, tmp_path):
    import os

    from src.repositories.postgres_memory_repository import PostgresMemoryRepository
    from src.repositories.sqlite_repository import SQLiteMemoryRepository

    if request.param == "sqlite":
        repo = SQLiteMemoryRepository(str(tmp_path / "kv.db"))
    elif os.environ.get("TEST_POSTGRES_URL"):
        from uuid import uuid4

        import psycopg
        from psycopg.conninfo import make_conninfo

        schema = "kv_test_" + uuid4().hex
        admin = psycopg.connect(os.environ["TEST_POSTGRES_URL"], autocommit=True)
        try:
            admin.execute(f"CREATE SCHEMA {schema}")
            repo = PostgresMemoryRepository(make_conninfo(os.environ["TEST_POSTGRES_URL"],
                                                         options=f"-csearch_path={schema}"))
            try:
                yield repo, request.param
            finally:
                repo.close()
        finally:
            admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            admin.close()
        return
    else:
        pytest.skip("需要 TEST_POSTGRES_URL")
    try:
        yield repo, request.param
    finally:
        repo.close()


def test_zero_memory_query_limit(kv_repository):
    from src.repositories.base import MemoryNote
    repo, _ = kv_repository
    repo.insert_note(MemoryNote(text="test", user_id=31, group_id=21, attribute="a"))
    repo.kv_set(31, 21, "a", "one")
    repo.kv_set(31, 21, "a", "two")
    for query, args in [(repo.list_notes, ()), (repo.list_current_notes, ()),
                        (repo.list_attribute_history, ("a",)), (repo.list_kv_history, ("a",))]:
        assert query(31, 21, *args, limit=0) == []
        assert query(31, 21, *args, limit=1)


def test_failed_memory_value_update_leaves_no_history(kv_repository):
    import sqlite3

    repo, backend = kv_repository
    repo.kv_set(41, 21, "a", "old")
    repo.commit()
    if backend == "sqlite":
        repo._conn.executescript("""
            CREATE TRIGGER reject_insert BEFORE INSERT ON memory_kv WHEN NEW.value='rejected'
            BEGIN SELECT RAISE(ABORT, 'rejected'); END;
            CREATE TRIGGER reject_update BEFORE UPDATE ON memory_kv WHEN NEW.value='rejected'
            BEGIN SELECT RAISE(ABORT, 'rejected'); END;
        """)
        rejected = sqlite3.IntegrityError
    else:
        from psycopg.errors import CheckViolation

        with repo._conn() as conn:
            conn.execute("ALTER TABLE memory_kv ADD CONSTRAINT reject_test_value CHECK (value <> 'rejected')")
        rejected = CheckViolation
    with pytest.raises(rejected):
        repo.kv_set(41, 21, "a", "rejected")
    repo.kv_set(41, 21, "a", "new")
    repo.commit()
    assert [v for v, _ in repo.list_kv_history(41, 21, "a")] == ["old"]


@pytest.mark.asyncio
async def test_note_version_failure_preserves_current_and_audit(kv_repository, tmp_path):
    repo, _ = kv_repository
    audit = tmp_path / "audit.log"
    manager = MemoryManager("unused", repository=repo, audit_log_path=str(audit))
    await manager.append_memory_text(1, 2, "喜欢咖啡")
    before = audit.read_bytes()
    # Both production schemas reject NULL confidence after the old version is expired.
    import sqlite3

    errors = (sqlite3.IntegrityError,)
    if kv_repository[1] == "postgres":
        from psycopg import IntegrityError
        errors += (IntegrityError,)
    with pytest.raises(errors):
        await manager.append_memory_text(1, 2, "讨厌咖啡", confidence=None)
    await manager.update_memory(1, 2, "other", "ok")
    assert manager.get_current_notes(1, 2) == ["喜欢咖啡"]
    assert audit.read_bytes() == before
    await manager.append_memory_text(1, 2, "讨厌咖啡")
    assert manager.get_current_notes(1, 2) == ["讨厌咖啡"]


def test_note_version_concurrent_first_insert(kv_repository, tmp_path, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    repo, backend = kv_repository
    peer = type(repo)(str(tmp_path / "kv.db") if backend == "sqlite" else repo.url)
    a, b = [MemoryManager("unused", repository=r) for r in (repo, peer)]
    first_read, second_done = Event(), Event()

    def delayed(read):
        def wrapper(*args, **kwargs):
            rows = read(*args, **kwargs)
            first_read.set()
            second_done.wait(0.5)
            return rows
        return wrapper

    for name in ("list_notes", "list_current_notes"):
        monkeypatch.setattr(repo, name, delayed(getattr(repo, name)))
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(asyncio.run, a.append_memory_text(5, 2, "喜欢咖啡"))
            assert first_read.wait(5)
            second = pool.submit(asyncio.run, b.append_memory_text(5, 2, "喜欢咖啡"))
            second.add_done_callback(lambda _: second_done.set())
            first.result(timeout=10)
            second.result(timeout=10)
        assert [n.text for n in repo.list_notes(5, 2)] == ["喜欢咖啡"]
    finally:
        peer.close()


@pytest.mark.asyncio
async def test_clear_removes_scoped_values_and_history(kv_repository):
    repo, _ = kv_repository
    manager = MemoryManager("unused", repository=repo)
    for uid, gid in [(1, 2), (1, 3), (2, 2)]:
        await manager.update_memory(uid, gid, "city", "old")
        await manager.update_memory(uid, gid, "city", "current")
    assert await manager.clear_user_memory(1, 2) == 1
    assert manager.get_memory_context(1, 2) == ""
    assert manager.list_kv_history(1, 2, "city") == []
    assert set(manager.iter_user_groups()) == {(1, 3), (2, 2)}
    for uid, gid in [(1, 3), (2, 2)]:
        assert repo.kv_list(uid, gid) == [("city", "current")]
        assert manager.list_kv_history(uid, gid, "city")[0][0] == "old"
    assert await manager.clear_user_memory(1, 2) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ["%", "_", "\\"])
async def test_forget_literal_keyword(kv_repository, keyword):
    from src.repositories.base import MemoryNote

    repo, _ = kv_repository
    manager = MemoryManager("unused", repository=repo)
    for text in ("保留", f"删除{keyword}这条"):
        repo.insert_note(MemoryNote(text=text, user_id=1, group_id=2))
    repo.commit()
    assert await manager.remove_notes_containing(1, 2, keyword) == 1
    assert manager.get_user_notes(1, 2) == ["保留"]


def test_legacy_import_ignores_invalid_text(kv_repository, tmp_path):
    import json

    repo, _ = kv_repository
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"1_2": {"notes": ["第一条", {"text": 13}, "最后一条"]}}))
    manager = MemoryManager(str(path), repository=repo)
    assert manager.get_user_notes(1, 2) == ["第一条", "最后一条"]
    assert path.with_suffix(".json.migrated").exists()


def test_legacy_import_retries_all_after_failure(kv_repository, tmp_path, monkeypatch):
    import json

    repo, _ = kv_repository
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"1_2": {"notes": ["第一条", "第二条"]}}))
    insert = repo.insert_note

    def fail_second(note):
        if note.text == "第二条":
            raise RuntimeError("interrupted")
        return insert(note)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "insert_note", fail_second)
        with pytest.raises(RuntimeError, match="interrupted"):
            MemoryManager(str(path), repository=repo)
    assert path.exists()
    assert repo.list_notes(1, 2) == []
    manager = MemoryManager(str(path), repository=repo)
    assert manager.get_user_notes(1, 2) == ["第一条", "第二条"]


def test_recent_note_limits_use_legacy_timestamps(kv_repository):
    from src.repositories.base import MemoryNote

    repo, _ = kv_repository
    for name, ts in [("new", 300), ("legacy", None), ("older", 200)]:
        repo.insert_note(MemoryNote(text=name, user_id=1, group_id=2, created_at=ts))
    repo.commit()
    for query in (repo.list_notes, repo.list_current_notes):
        assert [n.text for n in query(1, 2, limit=2)] == ["older", "new"]
        assert [n.text for n in query(1, 2)] == ["legacy", "older", "new"]
    assert repo.trim_notes(1, 2, keep=1) == 2
    assert [n.text for n in repo.list_notes(1, 2)] == ["new"]


@pytest.mark.asyncio
async def test_failed_forget_rolls_back_all_matches(kv_repository, tmp_path, monkeypatch):
    from src.repositories.base import MemoryNote

    repo, _ = kv_repository
    audit = tmp_path / "audit.log"
    manager = MemoryManager("unused", repository=repo, audit_log_path=str(audit))
    for text in ("回归一", "回归二"):
        repo.insert_note(MemoryNote(text=text, user_id=1, group_id=2))
    repo.commit()
    original = repo.delete_note
    attempted = []

    def interrupt(note_id):
        attempted.append(note_id)
        if len(attempted) == 2:
            raise RuntimeError("interrupted")
        original(note_id)

    monkeypatch.setattr(repo, "delete_note", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        await manager.remove_notes_containing(1, 2, "回归")
    repo.commit()
    assert manager.get_user_notes(1, 2) == ["回归一", "回归二"]
    assert not audit.exists()


def test_value_only_scope_is_enumerated(kv_repository):
    repo, _ = kv_repository
    repo.kv_set(91, 21, "city", "abc")
    repo.commit()
    assert (91, 21) in repo.iter_user_groups()


@pytest.mark.asyncio
async def test_note_append_commits_pending_repository_writes(tmp_path):
    from src.repositories.base import MemoryNote

    path = str(tmp_path / "nested.db")
    manager = MemoryManager(path)
    try:
        manager.repository.insert_note(MemoryNote(text="前一条", user_id=1, group_id=2))
        await manager.append_memory_text(1, 2, "后一条")
    finally:
        manager.close()
    reloaded = MemoryManager(path)
    try:
        assert reloaded.get_user_notes(1, 2) == ["前一条", "后一条"]
    finally:
        reloaded.close()
