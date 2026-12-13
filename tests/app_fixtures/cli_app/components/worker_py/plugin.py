"""CLI demo —— 工作组件：提供 flowerie.demo.greeter 服务的 greet 方法。

真实插件进程（runtime=python）。greet 是被调方（经 PluginBus 投递 plugin.call）。
"""


def on_startup(context, api=None):
    if api is not None:
        api.plugin.expose("greet", _greet)
    return None


def _greet(request):
    params = (request or {}).get("params") or {}
    name = str(params.get("name") or "world")
    return {"ok": True, "value": "hello " + name}


def on_message(event, api=None):
    """/notify：经 api.send_message 向引擎发 action 请求（记录端会记下这条动作）。"""
    text = str(event.get("text") or "")
    if text != "/notify":
        return None
    if api is not None:
        api.send_message({"group_id": event.get("group_id"), "message": "notified"})
    return None
