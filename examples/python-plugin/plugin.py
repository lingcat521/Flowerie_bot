"""Python 示例插件：与 TypeScript/Go/Rust/Java 示例**语义完全一致**（跨语言契约测试对照）。

协议与钩子说明见 docs/reference/plugin-protocol.md；本文件只用到最朴素的钩子（无第三方依赖）。
"""


API = {"api": None}


def on_startup(context, api=None):
    """握手后调用；异常会阻止插件启动（runner 会把异常回报引擎）。

    同时暴露一个可被其它插件调用的方法（任务书《通信》§五）：
    五种语言的示例插件暴露的方法名、字段与语义完全一致，跨语言契约测试逐项比对。
    """
    API["api"] = api
    if api is not None:
        api.plugin.expose("get_status", _get_status)
    return None


def _get_status(request):
    """被其它插件调用（plugin.call）：handler 收到**完整请求模型**，返回值就是 result。"""
    return {"plugin_id": str((request.get("target") or {}).get("plugin_id") or "python_demo"),
            "runtime": "python",
            "trace_id": str(request.get("trace_id") or ""),
            "hop_count": int(request.get("hop_count") or 0),
            "echo": request.get("params") or {}}


def comm_call(target, method, params=None, timeout=None):
    """控制面 hook：让引擎侧真实驱动本插件走一次 plugin.call（反向 op → Core → 目标）。

    失败**不抛出**，回结构化错误码（让引擎侧/测试能断言错误码，§二十一）。
    """
    kwargs = {} if timeout is None else {"timeout": int(timeout)}
    try:
        return {"ok": True,
                "result": API["api"].plugin.call(target, method, params or {}, **kwargs)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": getattr(e, "code", "PLUGIN_ERROR"), "message": str(e)}


def comm_emit(name, payload=None):
    """控制面 hook：广播事件（§九），返回 {ok, delivered, failed}。"""
    return API["api"].plugin.emit(name, payload or {})


def on_message(event, api=None):
    """收到消息 → 回 pong（与其它语言示例同一语义）。"""
    if str(event.get("text") or "") == "ping":
        return {"type": "send_message",
                "payload": {"group_id": event.get("group_id"), "message": "pong"}}
    return None


def on_command(event, api=None):
    """命令事件：/ping → pong（与其它语言示例同一语义，跨语言契约测试比对）。"""
    if str(event.get("text") or "") == "/ping":
        return {"type": "send_message",
                "payload": {"group_id": event.get("group_id"), "message": "pong"}}
    return None


def status(*_args):
    """控制面 hook（插件 WebUI 的数据钩子走同一条通道）：返回 storage 里的计数器。"""
    try:
        import json
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "storage", "counter.json")
        with open(path, encoding="utf-8") as fh:
            value = json.load(fh)
        return {"counter": value.get("n") if isinstance(value, dict) else None}
    except (OSError, ValueError):
        return {"counter": None}


def on_shutdown(context, api=None):
    return None


# ---------------- Plugin WebUI Protocol（任务书第 3 份 §六） ----------------
# 三个钩子对应三条协议方法：webui.page / webui.action / webui.asset。
# 路由、权限、校验、净化、隔离全部由引擎负责 —— 插件只提供内容。

def _storage_read(key):
    """读本插件自己的 storage（data/storage/<key>.json，与 SDK 的 storage.get 同一份文件）。"""
    try:
        import json
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "storage",
                            "%s.json" % key)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return ""


def _settings_form(plugin_id):
    """插件渲染页的 HTML：{{ nickname }} 由引擎 escape 后替换（受控模板变量）。"""
    return ("<h2>插件渲染页</h2>"
            "<p class=\"who\">这份 HTML 来自插件进程（webui.page），不是磁盘文件。</p>"
            "<form class=\"card\" method=\"post\" action=\"/panel/plugins/webui/%s/dynamic\">"
            "<input type=\"hidden\" name=\"plugin_action\" value=\"save\">"
            "<label>昵称 <input name=\"nickname\" value=\"{{ nickname }}\""
            " maxlength=\"64\"></label>"
            "<button type=\"submit\">保存</button></form>"
            "<p class=\"msg\">{{ message }}</p>" % plugin_id)


def webui_page(page_id, action, params, values):
    """HTML 文件页的模板变量（走 web_ui.entry 数据钩子，与其它语言同名同义）。"""
    return {"vars": {"nickname": _storage_read("nickname")}}


def webui_render(page, context):
    """webui.page：插件渲染页（引擎要 HTML，插件返回 HTML + 变量）。"""
    plugin_id = str((context.get("plugin") or {}).get("id") or "")
    return {"html": _settings_form(plugin_id),
            "vars": {"nickname": _storage_read("nickname")}}


def webui_action(page, action, form, context):
    """webui.action：同一个 save settings Action（五种语言语义完全一致）。"""
    if action != "save":
        return {"ok": False, "error": "未知动作: %s" % action}
    plugin_id = str((context.get("plugin") or {}).get("id") or "")
    nickname = str(form.get("nickname") or "")[:64]
    return {"html": _settings_form(plugin_id),
            "vars": {"nickname": nickname},
            "message": "已保存",
            "config_set": {"nickname": nickname},
            "storage_set": {"nickname": nickname}}


def webui_asset(path):
    """webui.asset：插件进程生成的资源（这里是动态 CSS；No-JS，没有 .js）。"""
    if path == "theme.css":
        return {"content_type": "text/css", "body": "body { color: #1f6feb; }"}
    return {"ok": False, "error": "资源不存在: %s" % path}


# ---------------- MCP facade（任务书《MCP 认证》§七 / §九） ----------------
# 与其它四语言示例**同名同义**：引擎/测试用 hook 真实驱动本插件的 MCP facade。
# 返回结构逐项同形；认证状态只有 type + configured，**绝不含 token / password**。
# 直接经插件 API（mcp_server / mcp_tools / mcp_call）调用：示例目录单独复制后
# 不需要额外携带 flowerie_sdk 包即可运行。

def _mcp_api_call(method, payload=None):
    api = API.get("api")
    if api is None:
        return {"ok": False, "error": "SDK 未接线（无 API 通道）"}
    fn = getattr(api, method, None)
    if fn is None:
        return {"ok": False, "error": "引擎不支持 %s" % method}
    try:
        out = fn(payload or {})
    except Exception as exc:  # noqa: BLE001 - 引擎/传输异常折叠成结果
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    return out if isinstance(out, dict) else {"ok": False, "error": "引擎返回非法结构"}


def _mcp_servers():
    out = _mcp_api_call("mcp_server")
    rows = out.get("servers") if out.get("ok") else None
    result = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        auth = row.get("auth")
        auth = auth if isinstance(auth, dict) else {}
        result.append({"name": str(row.get("name") or ""),
                       "url": str(row.get("url") or ""),
                       "auth": {"type": str(auth.get("type") or "none"),
                                "configured": bool(auth.get("configured"))}})
    return result


def mcp_demo(op, server=None, tool=None):
    """ops: servers / tools / auth / call（args=[op, server, tool]），失败折叠成结构化错误。"""
    try:
        if op == "servers":
            return {"ok": True, "servers": _mcp_servers()}
        if op == "tools":
            out = _mcp_api_call("mcp_tools")
            rows = out.get("tools") if out.get("ok") else None
            tools = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                tools.append({"server": str(row.get("server") or ""),
                              "allowed_tools": [str(t) for t in (row.get("allowed_tools") or [])]})
            return {"ok": True, "tools": tools}
        if op == "auth":
            target = str(server or "")
            info = {"type": "none", "configured": False}
            for item in _mcp_servers():
                if item["name"] == target:
                    info = item["auth"]
                    break
            return {"ok": True, "auth": info}
        if op == "call":
            out = _mcp_api_call("mcp_call", {"server": str(server or ""),
                                             "tool": str(tool or ""), "arguments": {}})
            if out.get("ok"):
                result = out.get("result", out.get("data", out.get("content")))
                return {"ok": True, "call": {"ok": True, "result": result, "error": ""}}
            return {"ok": True, "call": {"ok": False, "result": None,
                                         "error": str(out.get("error") or "调用失败")}}
    except Exception as e:  # noqa: BLE001 - 与其它 hook 一致：不让异常打断协议主循环
        return {"ok": False, "error": type(e).__name__ + ": " + str(e)}
    return {"ok": False, "error": "unknown op: " + str(op)}
