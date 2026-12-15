"""第四批审计回归：services-a 范围（摘要/迁移/梗总结/群管/回复解析/提示词/i18n）。

覆盖 audit4_services #1/#2/#3/#4/#5/#6/#7/#10/#12、
audit4_utils #9/#10/#11、audit4_adapters #3 与 services2 的 prompt_builder/reply_parser 观察项。
"""
import asyncio
import os
import sqlite3
import sys
import time
import types
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.services.daily_digest import DailyDigestService, DigestStore, load_archive_day
from src.services.privacy_archive import archive_message

SH = ZoneInfo("Asia/Shanghai")


def _ts(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=SH).timestamp()


# ---------- storage_migrate #1 / #6 ----------

class _FakePGCursor:
    def __init__(self, pg):
        self.pg = pg
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.pg.sqls.append(sql)
        self.rowcount = 0
        if sql.lstrip().upper().startswith("INSERT"):
            table = sql.split("INTO", 1)[1].split("(", 1)[0].strip()
            rows = self.pg.tables.setdefault(table, [])
            vals = tuple(params or ())
            if "WHERE NOT EXISTS" in sql:
                vals = vals[: len(vals) // 2]
            if vals not in rows:
                rows.append(vals)
                self.rowcount = 1
        return self


class _FakePG:
    def __init__(self):
        self.tables = {}
        self.sqls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakePGCursor(self)


def _make_sqlite_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE memory (note_id INTEGER PRIMARY KEY, user_id INTEGER, group_id INTEGER, text TEXT)")
    conn.execute("CREATE TABLE memory_kv_history (user_id INTEGER, group_id INTEGER, key TEXT, value TEXT, written_at REAL)")
    conn.execute("INSERT INTO memory VALUES (1, 7, 1, 'hello')")
    conn.execute("INSERT INTO memory_kv_history VALUES (7, 1, 'k0', 'v0', 0.5)")
    conn.execute("INSERT INTO memory_kv_history VALUES (7, 1, 'k1', 'v1', 0.6)")
    conn.commit()
    conn.close()


def test_storage_migrate_history_idempotent(tmp_path):
    from src.services.storage_migrate import _migrate_with_rollback
    db = str(tmp_path / "memory.db")
    _make_sqlite_db(db)
    pg = _FakePG()
    r1 = _migrate_with_rollback(db, "pg://x", "memory_kv_history", "", None, pg=pg)
    r2 = _migrate_with_rollback(db, "pg://x", "memory_kv_history", "", None, pg=pg)
    assert r1 == {"copied": 2} and r2 == {"copied": 0}
    assert len(pg.tables["memory_kv_history"]) == 2
    assert any("WHERE NOT EXISTS" in s and "ON CONFLICT DO NOTHING" in s for s in pg.sqls)


def test_storage_migrate_missing_table_still_skips(tmp_path):
    from src.services.storage_migrate import _migrate_with_rollback
    db = str(tmp_path / "memory.db")
    _make_sqlite_db(db)
    res = _migrate_with_rollback(db, "pg://x", "no_such_table", "note_id", None)
    assert res == {"copied": 0, "skipped": True}


def test_storage_migrate_view_read_error_not_swallowed(tmp_path):
    from src.services.storage_migrate import _migrate_with_rollback
    db = str(tmp_path / "memory.db")
    _make_sqlite_db(db)
    conn = sqlite3.connect(db)
    conn.execute("CREATE VIEW broken AS SELECT * FROM missing_table")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        _migrate_with_rollback(db, "pg://x", "broken", "note_id", None, pg=_FakePG())


def test_storage_migrate_missing_file_raises_not_silent_success(tmp_path):
    from src.services.storage_migrate import _migrate_with_rollback
    missing = str(tmp_path / "absent.db")
    with pytest.raises(sqlite3.OperationalError):
        _migrate_with_rollback(missing, "pg://x", "memory", "note_id", None, pg=_FakePG())
    assert not os.path.exists(missing)  # 不因探测而在磁盘上留下空库


def test_storage_migrate_locked_db_raises_and_rolls_back(tmp_path, monkeypatch):
    import src.services.storage_migrate as sm
    db = str(tmp_path / "memory.db")
    _make_sqlite_db(db)
    lock = sqlite3.connect(db)
    lock.execute("BEGIN EXCLUSIVE")
    lock.execute("UPDATE memory SET text='x' WHERE note_id=1")
    real_connect = sqlite3.connect
    proxy = SimpleNamespace(
        connect=lambda path: real_connect(path, timeout=0.05),
        Row=sqlite3.Row,
        Error=sqlite3.Error,
        OperationalError=sqlite3.OperationalError,
    )
    monkeypatch.setattr(sm, "sqlite3", proxy)
    pg = _FakePG()
    fake_psycopg = types.SimpleNamespace(connect=lambda url: pg)
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    try:
        with pytest.raises(sqlite3.OperationalError):
            sm.migrate(db, "pg://x")
        assert not any(s.lstrip().upper().startswith("INSERT") for s in pg.sqls)
    finally:
        lock.rollback()
        lock.close()


# ---------- daily_digest #2 / #3 / #4 / #5 / #10 ----------

class _DigestAI:
    def __init__(self, reply="摘要"):
        self.reply = reply
        self.calls = []

    async def chat_once(self, user_message, context="", **kwargs):
        self.calls.append(user_message)
        return self.reply, None


class _Profile:
    def __init__(self):
        self.calls = []

    def enabled(self):
        return True

    async def extract_from_day(self, gid, text):
        self.calls.append((gid, len(text)))
        return 1


class _DigestBudget:
    def __init__(self, cap=1000, gcap=300):
        self.config = SimpleNamespace(DAILY_AI_CALL_BUDGET=cap, GROUP_DAILY_AI_CALL_BUDGET=gcap)
        self.global_state = SimpleNamespace(
            ai_budget_date=datetime.now().strftime("%Y-%m-%d"),
            ai_budget_count=0, group_ai_budget_count={})
        self.spends = []

    def spend(self, group_id):
        self.spends.append(group_id)
        self.global_state.ai_budget_count += 1
        self.global_state.group_ai_budget_count[group_id] = (
            self.global_state.group_ai_budget_count.get(group_id, 0) + 1)


def _digest_stack(tmp_path, *, source="archive", max_chars=2000, min_msgs=3,
                  budget=None, profile=True):
    cfg = SimpleNamespace(
        DIGEST_SOURCE=source, ARCHIVE_ENABLED=True,
        ARCHIVE_BASE_DIR=str(tmp_path / "archive"),
        DIGEST_EXPORT_DIR=str(tmp_path / "exports"),
        DIGEST_TIMEZONE="Asia/Shanghai",
        DIGEST_MIN_MESSAGES=min_msgs, DIGEST_MAX_CHARS=max_chars,
        DIGEST_BUFFER_PER_GROUP=1000, DIGEST_MAX_GROUPS_PER_RUN=20)
    store = DigestStore(str(tmp_path / "digest.db"))
    ai = _DigestAI()
    prof = _Profile() if profile else None
    svc = DailyDigestService(cfg, ai, store, context_manager=None,
                             tz_name="Asia/Shanghai", profile_service=prof, budget=budget)
    return cfg, svc, store, ai, prof


async def test_digest_archive_consumes_buffer_newline_and_timestamp(tmp_path):
    cfg, svc, store, ai, _prof = _digest_stack(tmp_path)
    raw = _ts(2026, 12, 14, 10)
    archive_message(cfg, 100, 200, "hello\nworld", int(raw))
    for j in range(2):
        archive_message(cfg, 100, 200, f"普通{j}", int(raw) + 1 + j)
        svc.record_message(100, 200, f"普通{j}", ts=raw + 1 + j)
    # 换行原文 + 无 raw_time 的消息都在缓冲里
    svc.record_message(100, 200, "hello\nworld")
    stats = await svc.run_once(now=_ts(2026, 12, 15, 0, 5))
    assert stats["groups_processed"] == 1
    assert svc.buffered_count(100) == 0
    assert len(ai.calls) == 1


async def test_digest_archive_chunks_whole_day_once(tmp_path):
    cfg, svc, store, ai, prof = _digest_stack(tmp_path, max_chars=2000)
    raw = _ts(2026, 12, 14, 10)
    for i in range(50):
        archive_message(cfg, 100, 201, f"msg-{i:02d} " + "x" * 180, int(raw) + i)
    now = _ts(2026, 12, 15, 0, 5)
    st1 = await svc.run_once(now=now)
    assert st1["groups_processed"] == 1
    assert len(ai.calls) > 1
    assert any("msg-00" in c for c in ai.calls)
    assert any("msg-49" in c for c in ai.calls)
    assert len(prof.calls) == 1
    progress = store.load_progress(100)
    assert progress and progress[0] == "2026-12-14" and progress[2] is True
    calls_after = len(ai.calls)
    st2 = await svc.run_once(now=now)
    assert st2["groups_processed"] == 0
    assert len(ai.calls) == calls_after
    assert len(prof.calls) == 1


async def test_digest_archive_resumes_after_budget_stop(tmp_path):
    budget = _DigestBudget(cap=1, gcap=300)
    cfg, svc, store, ai, prof = _digest_stack(tmp_path, max_chars=2000, budget=budget)
    raw = _ts(2026, 12, 14, 10)
    for i in range(40):
        archive_message(cfg, 100, 201, f"msg-{i:02d} " + "y" * 180, int(raw) + i)
    now = _ts(2026, 12, 15, 0, 5)
    st1 = await svc.run_once(now=now)
    assert st1["groups_processed"] == 1
    calls_1 = len(ai.calls)
    assert calls_1 == 1  # 预算只够第一块
    assert not any("msg-39" in c for c in ai.calls)
    assert len(prof.calls) == 0
    assert budget.spends == [100]
    assert store.load_progress(100)[2] is False
    assert store.load(100)[0] != "2026-12-14"  # 未消费完不推进 last_date
    budget.config.DAILY_AI_CALL_BUDGET = 1000
    st2 = await svc.run_once(now=now)
    assert st2["groups_processed"] == 1
    assert any("msg-39" in c for c in ai.calls)
    assert len(prof.calls) == 1
    assert store.load_progress(100)[2] is True
    assert store.load(100)[0] == "2026-12-14"
    calls_after = len(ai.calls)
    st3 = await svc.run_once(now=now)
    assert st3["groups_processed"] == 0 and len(ai.calls) == calls_after


async def test_digest_archive_same_day_rerun_skips_and_legacy_last_date(tmp_path):
    cfg, svc, store, ai, prof = _digest_stack(tmp_path)
    raw = _ts(2026, 12, 14, 10)
    for i in range(5):
        archive_message(cfg, 100, 200, f"消息{i}", int(raw) + i)
    now = _ts(2026, 12, 15, 0, 5)
    st1 = await svc.run_once(now=now)
    st2 = await svc.run_once(now=now)
    assert (st1["groups_processed"], st2["groups_processed"]) == (1, 0)
    assert len(ai.calls) == 1 and len(prof.calls) == 1
    assert store.load(100)[0] == "2026-12-14"

    # 旧库：last_date 已是当天但无进度行 → 同样不重复摘要
    cfg2, svc2, store2, ai2, prof2 = _digest_stack(tmp_path / "legacy")
    for i in range(5):
        archive_message(cfg2, 100, 200, f"旧消息{i}", int(raw) + i)
    store2.save(100, "2026-12-14", "<daily-digest>旧</daily-digest>")
    st = await svc2.run_once(now=now)
    assert st["groups_processed"] == 0 and len(ai2.calls) == 0
    assert len(prof2.calls) == 0


async def test_digest_archive_catch_up_missed_days_and_loop_startup(tmp_path, monkeypatch):
    cfg, svc, store, ai, _prof = _digest_stack(tmp_path)
    raw = _ts(2026, 12, 14, 10)
    for i in range(4):
        archive_message(cfg, 100, 201, f"d14-{i}", int(raw) + i)
        archive_message(cfg, 100, 201, f"d13-{i}", int(raw) - 86400 + i)
    now = _ts(2026, 12, 15, 8)
    assert len(svc.archive_pending_days(now)) == 2
    stats = await svc.catch_up(now)
    assert stats["groups_processed"] == 2
    assert len(ai.calls) == 2
    assert store.load(100)[0] == "2026-12-14"
    assert svc.archive_pending_days(now) == []
    calls_after = len(ai.calls)
    stats2 = await svc.catch_up(now)
    assert stats2["groups_processed"] == 0 and len(ai.calls) == calls_after

    # run_loop 启动即补跑（不等下一个 00:00），随后 sleep 被取消退出
    called = []
    async def fake_catch_up(now=None):
        called.append(now)
        return {"status": "done", "groups_processed": 0, "groups_skipped": 0,
                "groups_failed": 0, "exported": 0}
    monkeypatch.setattr(svc, "catch_up", fake_catch_up)
    async def boom_sleep(*a, **k):
        raise asyncio.CancelledError
    monkeypatch.setattr("src.services.daily_digest.asyncio.sleep", boom_sleep)
    await svc.run_loop()
    assert called, "run_loop 启动必须先调用补跑"


async def test_digest_catch_up_buffer_uses_pending(tmp_path):
    cfg, svc, store, ai, _prof = _digest_stack(tmp_path, source="buffer", profile=False)
    store.save(100, "2026-12-13", "<daily-digest>旧</daily-digest>")
    for i in range(5):
        svc.record_message(100, 200, f"buf-{i}")
    now = _ts(2026, 12, 15, 8)
    assert svc.catch_up_pending(now) == [100]
    stats = await svc.catch_up(now)
    assert stats["groups_processed"] == 1 and len(ai.calls) == 1


def test_privacy_archive_uses_digest_timezone(tmp_path):
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        cfg = SimpleNamespace(ARCHIVE_ENABLED=True, ARCHIVE_BASE_DIR=str(tmp_path / "ar"),
                              ARCHIVE_RETENTION_DAYS=0, ARCHIVE_MAX_SIZE_MB=0,
                              DIGEST_TIMEZONE="Asia/Shanghai")
        raw = _ts(2026, 12, 14, 3)
        archive_message(cfg, 100, 200, "凌晨消息", int(raw))
        day_file = tmp_path / "ar" / "100" / "2026-12-14.txt"
        assert day_file.exists()
        assert "03:00:00" in day_file.read_text(encoding="utf-8")
        rows = load_archive_day(str(tmp_path / "ar"), 100, "2026-12-14", "Asia/Shanghai")
        assert rows and abs(rows[0][0] - raw) < 1
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


# ---------- meme_summary #7 ----------

class _MemeAI:
    def __init__(self, content='{"memes":[]}', fail=False):
        self.content = content
        self.fail = fail
        self.calls = 0

    async def chat_with_messages(self, messages, tools=None, tool_caller=None, tool_quota=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return self.content


class _Repo:
    def __init__(self):
        self.last = {}

    def set_last_run(self, gid, now):
        self.last[gid] = now

    def trim_group_to_max(self, gid, n):
        return 0


class _MemeMgr:
    def __init__(self):
        self.repository = _Repo()
        self.max_memes_per_group = 50
        self.buf = {100: ["哈哈", "哈哈哈", "笑死"]}
        self.finished = []

    def buffered_groups(self):
        return list(self.buf)

    def buffered_count(self, gid):
        return len(self.buf.get(gid, []))

    def summary_batch(self, gid):
        msgs = self.buf.get(gid, [])
        return list(msgs), (msgs[-1] if msgs else None)

    def finish_batch(self, gid, last):
        self.finished.append(gid)
        self.buf.pop(gid, None)

    def add_knowledge(self, *a, **k):
        return False, ""


async def test_meme_summary_spends_budget_on_success_not_failure():
    from src.services.meme_summary import MemeSummaryService
    cfg = SimpleNamespace(MCP_MAX_TOOL_CALLS=0)
    budget = _DigestBudget(cap=100, gcap=100)
    ai = _MemeAI()
    mgr = _MemeMgr()
    svc = MemeSummaryService(cfg, ai, mgr, budget=budget, min_messages=1)
    stats = await svc.run_once(now=1000.0)
    assert stats["groups_processed"] == 1 and ai.calls == 1
    assert budget.spends == [100]
    assert budget.global_state.ai_budget_count == 1
    assert budget.global_state.group_ai_budget_count[100] == 1

    mgr2 = _MemeMgr()
    ai2 = _MemeAI(fail=True)
    budget2 = _DigestBudget(cap=100, gcap=100)
    svc2 = MemeSummaryService(cfg, ai2, mgr2, budget=budget2, min_messages=1)
    stats2 = await svc2.run_once(now=1000.0)
    assert stats2["groups_failed"] == 1
    assert budget2.spends == [] and budget2.global_state.ai_budget_count == 0

    mgr3 = _MemeMgr()
    budget3 = _DigestBudget(cap=1, gcap=100)
    budget3.global_state.ai_budget_count = 1  # 已满
    ai3 = _MemeAI()
    svc3 = MemeSummaryService(cfg, ai3, mgr3, budget=budget3, min_messages=1)
    stats3 = await svc3.run_once(now=1000.0)
    assert stats3["groups_skipped"] == 1 and ai3.calls == 0
    assert budget3.spends == []


# ---------- group_admin #12 ----------

class _AdminAdapter:
    def __init__(self):
        self.calls = []

    async def mute(self, gid, uid, dur):
        self.calls.append(("mute", gid, uid, dur))
        return {"ok": True}


async def test_group_admin_ban_invalid_duration_returns_error():
    from src.services.group_admin import GroupAdminService
    cfg = SimpleNamespace(ADMIN_ROLE_CACHE_SECONDS=60, ADMIN_CONSOLE_ENABLED=True,
                          ADMIN_QQ_IDS=[], BOT_QQ=1)
    ad = _AdminAdapter()
    svc = GroupAdminService(ad, cfg)
    for bad in ("abc", "1.5", 1.5, {"x": 1}, [1]):
        r = await svc.execute("ban", 1, 2, duration=bad)
        assert r["ok"] is False and r["error"] == "禁言时长必须是整数秒", bad
    assert (await svc.execute("ban", 1, 2, duration=-1))["ok"] is False
    assert (await svc.ban(1, 2, "abc"))["ok"] is False
    assert ad.calls == []
    # 空/None 保持 0=解除；超大整数不抛异常，透传平台
    assert (await svc.execute("ban", 1, 2, duration=""))["ok"] is True
    assert (await svc.execute("ban", 1, 2, duration=None))["ok"] is True
    assert (await svc.execute("ban", 1, 2, duration=10 ** 18))["ok"] is True
    assert (await svc.execute("ban", 1, 2, duration="600"))["ok"] is True
    assert [c[3] for c in ad.calls] == [0, 0, 10 ** 18, 600]


# ---------- i18n #9 / #10 / #11 ----------

def test_i18n_negotiate_q0_excludes_wildcard_and_system(monkeypatch):
    from src.services.i18n.negotiate import negotiate, parse_accept_language
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(key, raising=False)
    assert parse_accept_language("zh;q=0") == []
    assert negotiate("en-US;q=0", system_lang="en-US") == "zh-CN"
    assert negotiate("en-US;q=0, *", system_lang="en-US") == "zh-CN"
    assert negotiate("en;q=0", system_lang="en-US") == "zh-CN"
    assert negotiate("zh-CN;q=0", system_lang="en-US") == "en-US"
    assert negotiate("zh-CN;q=0, *", system_lang="en-US") == "en-US"
    assert negotiate("zh;q=0", system_lang="zh-CN") == "en-US"
    # 非排除场景保持原语义
    assert negotiate("zh-CN;q=0, en-US") == "en-US"
    assert negotiate("en-US;q=0, ja-JP") == "ja-JP"


def test_i18n_format_number_decimals_and_negative_zero():
    from src.services.i18n.format import format_number
    assert format_number(5, "en-US", decimals=2) == "5.00"
    assert format_number(5, "de-DE", decimals=3) == "5,000"
    assert format_number(1234, "en-US", decimals=2) == "1,234.00"
    assert format_number(-5, "en-US", decimals=2) == "-5.00"
    assert format_number(-0.001, "en-US", decimals=2) == "0.00"
    assert format_number(-0.001, "de-DE", decimals=2) == "0,00"
    assert format_number(-1e-12, "en-US") == "0"
    assert format_number(0, "en-US", decimals=2) == "0.00"


def test_i18n_template_attr_error_degrades_to_source(tmp_path):
    from src.services.i18n import CatalogStore, build_context
    ns = tmp_path / "common"
    ns.mkdir(parents=True)
    (ns / "zh-CN.po").write_text(
        'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\n'
        'msgid "bad"\nmsgstr "{name.missing}"\n',
        encoding="utf-8")
    ctx = build_context(locale="zh-CN", store=CatalogStore(tmp_path))
    assert ctx.tr("common.bad", name="x") == "{name.missing}"


# ---------- reply_parser adapters #3 + observation ----------

def _reply_cfg(**over):
    base = dict(SPLIT_REPLY_ENABLED=True, SPLIT_REPLY_LOWER=40,
                SPLIT_REPLY_DISABLE_AT=100, MAX_REPLY_LENGTH=40,
                STICKER_MARKER_ENABLED=True)
    base.update(over)
    return SimpleNamespace(**base)


def test_reply_parser_disable_at_three_bands():
    from src.core.reply_splitter import SplitSegments
    from src.services.reply_parser import parse_reply_content
    cfg = _reply_cfg()
    long_text = "字" * 180
    reply, _ = parse_reply_content(long_text, cfg)
    assert isinstance(reply, str) and reply == long_text
    mid_text = "字" * 60
    reply, _ = parse_reply_content(mid_text, cfg)
    assert isinstance(reply, str) and reply == mid_text
    short_split = "你好 世界 再见"
    reply, _ = parse_reply_content(short_split, cfg)
    assert isinstance(reply, SplitSegments) and list(reply) == ["你好", "世界", "再见"]
    short_plain = "你好呀"
    reply, _ = parse_reply_content(short_plain, cfg)
    assert isinstance(reply, str) and reply == short_plain
    # 明确按 SPLIT_REPLY_DISABLE_AT 判定：35 字 (<lower 40) 但 > disable_at 30 → 整条发送
    cfg2 = _reply_cfg(SPLIT_REPLY_DISABLE_AT=30, MAX_REPLY_LENGTH=10)
    whole = " ".join(["词"] * 18)
    assert len(whole) == 35
    reply, _ = parse_reply_content(whole, cfg2)
    assert isinstance(reply, str) and reply == whole
    # 分句关闭时保留旧长度上限
    reply, _ = parse_reply_content("abcdefghijklmno", _reply_cfg(SPLIT_REPLY_ENABLED=False,
                                                                MAX_REPLY_LENGTH=10))
    assert reply == "abcdefghij..."


def test_reply_parser_extract_multi_filters_non_strings():
    from src.services.reply_parser import extract_multi_messages
    raw = '{"messages": [null, {"a": 1}, 123, ["x"], " ok ", "b"]}'
    assert extract_multi_messages(raw) == ["ok", "b"]
    assert extract_multi_messages('{"messages": [null, {"a": 1}, 123]}') is None


# ---------- prompt_builder observation ----------

def test_prompt_builder_omits_empty_meme_block(monkeypatch):
    from src.services import prompt_builder as pb

    def fake_sanitize(text):
        if text == "被清空的知识":
            return "   ", True
        return text, False

    monkeypatch.setattr(pb, "sanitize_untrusted_text", fake_sanitize)
    cfg = SimpleNamespace(MAX_AI_INPUT_CHARS=2000, MEMORY_ENABLED=True)
    kw = dict(config=cfg, memory_manager=None, user_message="hi", context="",
              user_id=1, group_id=100, custom_prompt="", is_mentioned=False,
              persona_text="你是花璃")
    _, sp = pb.build_system_prompt(meme_context="被清空的知识", **kw)
    assert "本群梗/黑话知识" not in sp
    _, sp2 = pb.build_system_prompt(meme_context="电子宠物", **kw)
    assert "本群梗/黑话知识" in sp2 and "电子宠物" in sp2
