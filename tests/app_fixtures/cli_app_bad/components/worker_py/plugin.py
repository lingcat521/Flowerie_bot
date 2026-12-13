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
    """非命令消息直接忽略（演示事件通道的空动作）。"""
    return None
