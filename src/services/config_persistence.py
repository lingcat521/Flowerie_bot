"""Recover committed configuration and import newer manual .env edits at startup."""

import json
import os
import sqlite3
from typing import Dict

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


def load_persisted(service) -> int:
    live = {}
    imports = {}
    saved = dict(service.repository.list_configs())
    env_values: Dict[str, str] = {}
    env_mtime = 0.0
    pending_env = set()
    if service.env_store is not None:
        pending_env = service.repository.pending_env_config_keys()
        try:
            env_values = service.env_store.read_values()
            env_mtime = os.path.getmtime(service.env_store._path)
        except OSError:
            env_mtime = 0.0
    for key, value in saved.items():
        if key not in service.SCHEMA:
            logger.warning("config_persisted_unknown key=%s（跳过）", key)
            continue
        # .env 较新优先：本地手工修改的 .env 值覆盖 db 旧值（并同步 db）
        _cat, ctype, _secret, _hot, _desc = service.SCHEMA[key]
        if key not in pending_env and env_values.get(key) is not None and env_mtime > 0:
            meta = service.repository.get_config_meta(key)
            db_ts = meta[1] if meta else 0.0
            raw = env_values[key]
            # Older releases copied the mirror's JSON verbatim into a line-based DB row.
            mirrored_array = ctype == "textarea" and raw == value and raw.lstrip().startswith("[")
            if env_mtime > db_ts or mirrored_array:
                if ctype == "textarea" and raw.lstrip().startswith("["):
                    try:
                        lines = json.loads(raw)
                    except ValueError:
                        lines = None
                    if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
                        candidate = service._pack_lines(lines)
                    else:
                        candidate = None
                elif key == "SEARCH_SEARXNG_INSTANCES" and "\n" not in raw:
                    candidate = service._pack_lines([url.strip() for url in raw.split(",") if url.strip()])
                else:
                    candidate = service._validate(key, ctype, raw)
                if candidate is not None:
                    if candidate != value:
                        imports[key] = candidate
                    value = candidate
        if service._validate(key, ctype, str(value)) is None:
            logger.warning("config_persisted_invalid key=%s（跳过，使用 .env/默认值）", key)
            continue
        try:
            live[key] = service._coerce(ctype, str(value))
        except Exception as e:  # noqa: BLE001 - 一行可读，不刷栈（字段缺失/类型不符）
            logger.warning("config_persisted_apply_failed key=%s err=%s: %s（已跳过，不影响启动）",
                           key, type(e).__name__, str(e)[:120])
    if imports:
        try:
            service.repository.set_configs(imports)
        except sqlite3.Error:
            # Use the durable values if importing a manual edit failed.
            logger.warning("config_env_import_failed keys=%s", sorted(imports))
            for key in imports:
                ctype = service.SCHEMA[key][1]
                original = service._validate(key, ctype, str(saved[key]))
                if original is None:
                    live.pop(key, None)
                else:
                    live[key] = service._coerce(ctype, str(saved[key]))
    service._publish(live)
    if pending_env:
        service._sync_env()
    if live:
        logger.info(
            "config_persisted_applied count=%d", len(live),
            extra={"event": "config_persisted_applied", "count": len(live)},
        )
    return len(live)
