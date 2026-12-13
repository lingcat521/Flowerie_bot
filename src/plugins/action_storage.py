"""插件 Action 边界：键值存储与沙箱文件（storage）。

从 PluginManager._run_action 抽出的 kv_* / file_read / file_write 分支。
KV 落在 settings.db（每插件命名空间隔离），文件读写限定在插件自身目录内。

行为与抽取前逐字一致：key 长度、值大小、路径越界一律显式拒绝。
"""
from typing import Any, Dict

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class StorageActionsMixin:
    """KV 与文件动作（宿主需提供 self.repository / self._file_read / self._file_write）。"""

    async def _act_kv_get(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        key = str(payload.get("key") or "")
        if not key or len(key) > 128:
            return {"ok": False, "error": "kv_get 需要 key（≤128 字符）"}
        value = self.repository.get_plugin_kv(plugin_id, key)
        if value is None:
            return {"ok": True, "exists": False, "value": None}
        return {"ok": True, "exists": True, "value": value}

    async def _act_kv_set_delete(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        key = str(payload.get("key") or "")
        if not key or len(key) > 128:
            return {"ok": False, "error": f"{action_type} 需要 key（≤128 字符）"}
        if action_type == "kv_set":
            value = payload.get("value")
            serialized = _json_dumps(value) if not isinstance(value, str) else value
            if len(serialized.encode("utf-8")) > 64 * 1024:
                return {"ok": False, "error": "kv 值过大（>64KB）"}
            self.repository.set_plugin_kv(plugin_id, key, serialized)
            return {"ok": True, "key": key}
        self.repository.delete_plugin_kv(plugin_id, key)
        return {"ok": True, "key": key}

    async def _act_kv_list(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        items = self.repository.list_plugin_kv(plugin_id)
        return {"ok": True, "items": [{"key": k, "value": _json_loads(v)} for k, v in items]}

    async def _act_file_read(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        rel = str(payload.get("path") or "").strip()
        return self._file_read(plugin_id, rel)

    async def _act_file_write(self, plugin_id: str, action_type: str, payload: Dict[str, Any]) -> dict:
        rel = str(payload.get("path") or "").strip()
        data = str(payload.get("data") or "")
        return self._file_write(plugin_id, rel, data)


def _json_dumps(value) -> str:
    """与 manager._json_dumps 逐字一致（KV 值序列化口径必须相同）。"""
    import json as _j
    return _j.dumps(value, ensure_ascii=False)


def _json_loads(value: str):
    """与 manager._json_loads 逐字一致。"""
    import json as _j
    try:
        return _j.loads(value)
    except Exception:  # noqa: BLE001
        return value
