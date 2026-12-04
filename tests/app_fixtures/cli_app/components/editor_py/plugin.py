"""CLI demo —— 编辑组件：收到 /greet 命令时调用 greeter 服务并回刊。

真实插件进程（runtime=python），由 tools/app_cli.py test 经 PluginRuntime 启动、
PluginBus 调用。本文件只用于作者工具的端到端验收。
"""


def on_startup(context, api=None):
    """注册被调方法（editor 也提供 echo 给别的组件演示双向契约）。"""
    if api is not None:
        api.plugin.expose("publish", _publish)
    return None


def _publish(request):
    params = (request or {}).get("params") or {}
    lines = params.get("lines") or []
    return {"ok": True, "value": {"published": len(lines), "lines": list(lines)}}


def on_message(event, api=None):
    """收到群命令 /greet：经 greeter 服务取问候语并作为动作发回。"""
    text = str(event.get("text") or "")
    if not text.startswith("/greet"):
        return None
    if api is None:
        return {"type": "send_message", "group_id": event.get("group_id"),
                "message": "greeter 不可用"}
    result = api.plugin.call("worker_py", "greet", {"name": text[7:].strip() or "world"})
    value = (result or {}).get("value") if isinstance(result, dict) else None
    message = value if value else "greet 失败"
    return {"type": "send_message", "group_id": event.get("group_id"), "message": message}
