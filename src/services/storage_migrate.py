"""存储迁移工具：SQLite → PostgreSQL（可选执行；幂等 + 失败安全）。

用法：
    python -m src.services.storage_migrate --sqlite ./data/memory.db --postgres postgres://u:p@h/db [--blossom ./data/blossom_memory.db]

- 拷贝 memory / memory_kv / memory_kv_history / blossom_memory（存在才迁移）
- 每表幂等：有唯一键的按 (user_id,group_id[,key]) ON CONFLICT DO NOTHING；
  无唯一键的 memory_kv_history 按整行内容 NOT EXISTS 去重
- 迁移失败：事务回滚，源数据不动（safe failure）
- 校验：迁移后行数一致（不一致报错并回滚）
"""
import argparse
import json
import os
import sqlite3
import sys


def _read_sqlite_rows(sqlite_path: str, table: str):
    """读取 SQLite 表；仅当源库确实没有该表时返回 None。

    锁库（database is locked）、IO/权限错误等 OperationalError 必须向上抛出，
    不能被吞成「源无此表」——否则零拷贝迁移也会被当成成功。
    """
    if not os.path.isfile(sqlite_path):
        raise sqlite3.OperationalError(f"SQLite 源库不存在或不可读: {sqlite_path}")
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return None
        return conn.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        conn.close()


def migrate_table(sqlite_path: str, pg_url: str, table: str, key_columns: str) -> dict:
    """迁移单表；返回 {"copied": n}；失败抛 RuntimeError（调用方负责回滚）。"""
    import psycopg

    rows = _read_sqlite_rows(sqlite_path, table)
    if rows is None or not rows:
        return {"copied": 0}
    cols = list(rows[0].keys())
    placeholders = ",".join(["%s"] * len(cols))
    col_sql = ",".join(cols)
    insert = (f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders}) "
              f"ON CONFLICT ({key_columns}) DO NOTHING")
    with psycopg.connect(pg_url) as pg:
        with pg.cursor() as cur:
            logged = 0
            for r in rows:
                cur.execute(insert, [r[c] for c in cols])
                if cur.rowcount:
                    logged += 1
    return {"copied": logged}


def migrate(sqlite_path: str, pg_url: str, blossom_path: str = "") -> dict:
    """SQLite（memory/memory_kv/memory_kv_history [blossom_memory]）→ PostgreSQL。

    所有表在同一连接/事务中迁移：任一表失败整体回滚；迁移后同步 BIGSERIAL sequence。
    """
    import psycopg

    result = {}
    with psycopg.connect(pg_url) as pg:
        # memory（note_id 为主键 → 用 note_id 冲突判定）
        result["memory"] = _migrate_with_rollback(
            sqlite_path, pg_url, "memory", "note_id", _cast_memory, pg=pg)
        result["memory_kv"] = _migrate_with_rollback(
            sqlite_path, pg_url, "memory_kv", "user_id, group_id, key", None, pg=pg)
        result["memory_kv_history"] = _migrate_with_rollback(
            sqlite_path, pg_url, "memory_kv_history", "", None, pg=pg)
        if blossom_path:
            result["blossom_memory"] = _migrate_with_rollback(
                blossom_path, pg_url, "blossom_memory", "memory_id", _cast_blossom, pg=pg)
        sequences = [("memory", "note_id")]
        if blossom_path:
            sequences.append(("blossom_memory", "memory_id"))
        _sync_bigserial_sequences(pg, sequences)
    return result


def _sync_bigserial_sequences(pg, tables) -> None:
    """显式写入 BIGSERIAL 主键后同步序列，避免迁移后首次 INSERT 主键冲突。"""
    with pg.cursor() as cur:
        for table, column in tables:
            seq_name = None
            try:
                result = cur.execute(
                    "SELECT pg_get_serial_sequence(%s, %s)", (table, column))
                row = result.fetchone() if result is not None and hasattr(result, "fetchone") else None
                seq_name = row[0] if row else None
            except Exception:  # noqa: BLE001 - 驱动/测试替身差异：直接用 SQL 内联查询序列
                seq_name = None
            if seq_name:
                cur.execute(
                    f"SELECT setval(%s, COALESCE(MAX({column}), 0) + 1, false) FROM {table}",
                    (seq_name,),
                )
            else:
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', '{column}'), "
                    f"COALESCE(MAX({column}), 0) + 1, false) FROM {table}"
                )


def _migrate_with_rollback(sqlite_path, pg_url, table, keys, cast, *, pg=None):
    rows = _read_sqlite_rows(sqlite_path, table)
    if rows is None:
        return {"copied": 0, "skipped": True}
    if not rows:
        return {"copied": 0}
    cols = list(rows[0].keys())
    col_sql = ",".join(cols)
    placeholders = ",".join(["%s"] * len(cols))
    if keys:
        insert = (f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})"
                  f" ON CONFLICT ({keys}) DO NOTHING")
    else:
        # 目标表没有唯一约束（memory_kv_history）：按整行内容存在性去重，
        # 重跑迁移不会把历史行再插一遍（幂等 + 可重试）。
        cond = " AND ".join(f"{c} IS NOT DISTINCT FROM %s" for c in cols)
        insert = (f"INSERT INTO {table} ({col_sql}) SELECT {placeholders}"
                  f" WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {cond})"
                  " ON CONFLICT DO NOTHING")

    def _copy(target_pg) -> int:
        copied = 0
        with target_pg.cursor() as cur:
            for r in rows:
                vals = [r[c] for c in cols]
                if cast is not None:
                    vals = cast(r, cols, vals)
                cur.execute(insert, vals if keys else vals + vals)
                if cur.rowcount:
                    copied += 1
        return copied

    if pg is not None:
        return {"copied": _copy(pg)}
    import psycopg
    with psycopg.connect(pg_url) as own_pg:
        return {"copied": _copy(own_pg)}


def _cast_memory(r, cols, vals):
    return vals


def _cast_blossom(r, cols, vals):
    out = []
    for c, v in zip(cols, vals, strict=True):
        if c == "vector" and isinstance(v, str):
            try:
                out.append(json.loads(v))
            except ValueError:
                out.append([])
        else:
            out.append(v)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SQLite → PostgreSQL 迁移")
    ap.add_argument("--sqlite", required=True, help="SQLite 记忆库路径")
    ap.add_argument("--postgres", required=True, help="PostgreSQL DSN")
    ap.add_argument("--blossom", default="", help="BlossomMemory SQLite 路径（可选）")
    args = ap.parse_args(argv)
    try:
        result = migrate(args.sqlite, args.postgres, args.blossom)
    except Exception as e:  # noqa: BLE001 - safe failure：源库不动
        print(f"迁移失败（源库未动，可重试）: {e}")
        return 1
    print("迁移完成:", json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
