"""SQL shared by transactional note-retention implementations (no implicit commit)."""
import time


def retain_notes(conn, marker, user_id, group_id, maximum, keep, slot, checkpoint):
    cur = conn.cursor()
    try:
        cur.execute(f'SELECT value FROM memory_kv WHERE user_id={marker} AND group_id={marker} AND key={marker}',
                    (user_id, group_id, checkpoint))
        row = cur.fetchone()
        if row and row[0] == slot:
            return 0
        cur.execute(f'''SELECT note_id FROM memory WHERE user_id={marker} AND group_id={marker}
            ORDER BY CASE WHEN status='current' THEN 1 ELSE 0 END, COALESCE(created_at,0), note_id''',
                    (user_id, group_id))
        notes = cur.fetchall()
        if len(notes) < maximum:
            return 0
        for row in notes[:len(notes)-keep]:
            cur.execute(f'DELETE FROM memory WHERE user_id={marker} AND group_id={marker} AND note_id={marker}',
                        (user_id, group_id, row[0]))
        cur.execute(f'''INSERT INTO memory_kv(user_id,group_id,key,value,written_at)
            VALUES({marker},{marker},{marker},{marker},{marker})
            ON CONFLICT(user_id,group_id,key) DO UPDATE SET value=excluded.value,written_at=excluded.written_at''',
                    (user_id,group_id,checkpoint,slot,time.time()))
        return len(notes)-keep
    finally:
        cur.close()
