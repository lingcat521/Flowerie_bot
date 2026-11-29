"""Recover committed configuration and import newer manual .env edits at startup."""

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
        if key not in pending_env and key in env_values and env_mtime > 0:
            meta = service.repository.get_config_meta(key)
            db_ts = meta[1] if meta else 0.0
            if env_mtime > db_ts:
                candidate = service._validate(key, ctype, str(env_values[key]))
                if candidate is not None:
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
                    live[key] = service._coerce(ctype, original)
    service._publish(live)
    if pending_env:
        service._sync_env()
    if live:
        logger.info(
            "config_persisted_applied count=%d", len(live),
            extra={"event": "config_persisted_applied", "count": len(live)},
        )
    return len(live)
