"""MEMORY_ENABLED gate 回归：关闭时不读/写长期记忆（参数曾丢失——CI 黑盒抓出）。"""
import asyncio
import os
import tempfile

from src.services.memory_manager import MemoryManager


class StubRepo:
    """最小 repository 桩（record 交互）。"""

    def __init__(self):
        self.notes = []
        self.calls = []

    def list_notes(self, user_id, group_id, limit=None):
        self.calls.append(("list", user_id, group_id))
        return self.notes

    def list_current_notes(self, user_id, group_id, limit=None):
        return [n for n in self.list_notes(user_id, group_id, limit) if n.status == "current"]

    def list_all_notes(self):
        return []

    def iter_user_groups(self):
        return []

    def trim_notes(self, user_id, group_id, keep):
        return 0

    def commit(self):
        pass

    def kv_list(self, user_id, group_id):
        return []

    def count_notes(self, user_id, group_id):
        return 0

    def insert_note(self, note):
        self.calls.append(("insert", note.user_id, note.group_id, note.text))
        return 1

    def close(self):
        pass


def make_mgr(enabled):
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    repo = StubRepo()
    return MemoryManager(db, 0, None, 30, repository=repo, memory_enabled=enabled), repo


def test_disabled_skips_reads_and_writes():
    mm, repo = make_mgr(False)
    assert mm.get_memory_context(1, 2) == ""
    assert repo.calls == []                      # 未读
    asyncio.run(mm.append_memory_text(1, 2, "我喜欢奶茶"))
    assert repo.calls == []                      # 未写
    mm.close()


def test_enabled_reads_and_writes():
    mm, repo = make_mgr(True)
    from src.repositories.base import MemoryNote
    mm.repository.notes = [MemoryNote(text="奶茶", user_id=1, group_id=2)]
    mm.get_memory_context(1, 2)
    assert ("list", 1, 2) in repo.calls
    asyncio.run(mm.append_memory_text(1, 2, "我最怕黑"))
    assert any(c[0] == "insert" for c in repo.calls)
    mm.close()


def test_main_passes_memory_enabled():
    src = open("main.py", encoding="utf-8").read()
    assert "memory_enabled=lambda: config.MEMORY_ENABLED" in src


def test_memory_switch_applies_to_live_service_and_history(tmp_path):
    enabled = True
    mm = MemoryManager(str(tmp_path / "memory.db"), memory_enabled=lambda: enabled)
    try:
        asyncio.run(mm.append_memory_text(1, 2, "喜欢咖啡"))
        asyncio.run(mm.update_memory(1, 2, "city", "old"))
        asyncio.run(mm.update_memory(1, 2, "city", "new"))
        enabled = False
        asyncio.run(mm.update_memory(1, 2, "city", "disabled"))
        asyncio.run(mm.append_memory_text(1, 2, "怕黑"))
        assert mm.get_user_memory(1, 2) == {"notes": []}
        assert mm.get_current_notes(1, 2) == mm.get_user_notes(1, 2) == []
        assert mm.list_kv_history(1, 2, "city") == mm.list_attribute_history(1, 2, "咖啡") == []
        assert mm.get_memory_context(1, 2) == ""
        enabled = True
        assert mm.get_user_notes(1, 2) == ["喜欢咖啡"]
        assert mm.repository.kv_list(1, 2) == [("city", "new")]
        enabled = False
        assert asyncio.run(mm.clear_user_memory(1, 2)) == 2
        enabled = True
        assert mm.get_memory_context(1, 2) == ""
    finally:
        mm.close()
