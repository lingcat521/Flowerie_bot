"""花璃群刊 · 编辑组件（§6.1 首发应用「花璃群刊」的入口组件，runtime=python）。

逐句对应 §6.1：

- 「群成员输入 `/群刊 猫猫`，Python 编辑插件通过已有的 knowledge_list 取回本群相关词条」
  → ``on_message`` 里只走引擎 action ``api.knowledge_list``（对应权限
  ``read_group_knowledge``，即 §6.1 的「读本群知识」）。本组件**不在插件内假造**词条：
  知识条目一律来自引擎侧的 action 回执，每条查询都经记录端可见。
- 「把选好的标题和条目交给 TypeScript 排版插件。排版只返回文本行，编辑插件负责发刊」
  → 经 ``api.plugin.call(<排版器>, "render", 稿件)``（跨进程 plugin.call op，
  遵循 §6.3 的绑定）拿到 ``{lines}``，再用 ``send_message`` 发回本群
  （对应权限 ``send_message``，即 §6.1 的「发回本群」；v1 引擎的群消息下行 action 名为
  ``send_message(group_id)``，语义与 §6.1 的「发回本群」一致）。
- 「WebUI 可以预览相同的一期，并保存草稿」→ 同一期草稿 = 标题 + 条目 + 排版结果，
  落组件 ``data/``（``draft.json`` 为最新一期；``drafts/<digest>.json`` 为存档）。
  ``latest_draft`` 方法返回与磁盘**同一份**内容，WebUI 预览与发刊内容不漂移。

绑定（§6.1「下一版想换成另一位作者写的 Go 排版器」）：排版提供方由部署期的绑定文件
``data/binding.json`` 决定（``{"provider": "<已锁定的排版组件 id>"}``，由宿主按
``flowerie.lock.json`` 写入）；文件缺失时回落应用清单 ``flowerie.app.json`` 里的默认提供方
``layout_ts``。替换排版器不需要改本组件一行代码，也不需要新增任何群权限。

安全边界：本进程只经引擎 action 读写群知识 / 发群消息；草稿只落组件 ``data/``。
"""
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

#: 群刊命令前缀（§6.1「群成员输入 `/群刊 猫猫`」）
COMMAND_PREFIX = "/群刊"
#: 排版服务契约（与 components/*/services.json、flowerier.app.json 的 binding 一致）
LAYOUT_SERVICE = "flowerie.journal.layout"
LAYOUT_SERVICE_MAJOR = 1
RENDER_METHOD = "render"
#: flowerer.app.json 当前锁定的默认排版提供方（layout_ts；替换实现见 binding.json）
DEFAULT_LAYOUT_PROVIDER = "layout_ts"
#: 草稿 JSON schema（供 WebUI 预览对账，跨组件稳定）
DRAFT_SCHEMA = "flowerie.journal.draft/1"
APP_REVISION = "group_journal@1.0.0"
MAX_ITEMS = 8
KNOWLEDGE_LIMIT = 20
DRAFT_FILE = "draft.json"
DRAFTS_DIR = "drafts"

#: on_startup 注入的运行时上下文（data_dir 等）
_STARTUP: Dict[str, Any] = {}
#: 最新一期草稿（进程内缓存，与磁盘同一份）
_LATEST_DRAFT: Optional[Dict[str, Any]] = None


# --------------------------------------------------------------------------------------
# 生命周期钩子（真实插件进程：python_runner 的 initialize → on_startup / event → on_message）
# --------------------------------------------------------------------------------------

def on_startup(context: Any, api: Any = None) -> None:
    """握手后注册可被其它组件/管理面调用的方法（能力 plugin.call 由 SDK 握手声明）。"""
    _STARTUP.clear()
    _STARTUP.update(dict(context or {}))
    if api is not None:
        comm_api = getattr(api, "plugin", None)
        if comm_api is not None:
            comm_api.expose("render_digest", _exposed_render_digest)
            comm_api.expose("latest_draft", _exposed_latest_draft)
    return None


def on_message(event: Dict[str, Any], api: Any = None) -> Optional[List[Dict[str, Any]]]:
    """收到群消息：识别 `/群刊 <关键词>` → 取本群知识 → 排版 → 发刊（§6.1 主链路）。

    发刊走引擎 action 通道（``api.send_message``，对应权限 ``send_message``，即 §6.1 的
    「发回本群」；真引擎里由 ``send_message`` action 发到本群，记录端可见）。api 不可用时
    （脱离引擎的孤立运行）回退为事件动作返回，让调用方自行处理。
    """
    text = str(event.get("text") or "")
    if not text.startswith(COMMAND_PREFIX):
        return None
    keyword = text[len(COMMAND_PREFIX):].strip()
    group_id = event.get("group_id")
    title = "花璃群刊 · %s" % keyword if keyword else "花璃群刊"
    items, _knowledge_error = _fetch_group_knowledge(api, group_id, keyword)
    draft = {"title": title, "items": items}
    provider = _layout_provider()
    rendered = _render_draft(api, provider, draft)
    record = _save_draft(draft, provider, rendered)
    message = _issue_message(rendered, provider)
    send_message = getattr(api, "send_message", None)
    if callable(send_message):
        send_message({"group_id": group_id, "message": message, "digest": record["digest"]})
        return None
    return [{"type": "send_message", "group_id": group_id, "message": message,
             "digest": record["digest"]}]


def _issue_message(rendered: Dict[str, Any], provider: str) -> str:
    """把排版结果编成发刊文本；排版失败时不吞错，错误说明随发刊动作送回本群。"""
    if rendered.get("ok"):
        return "\n".join(rendered["lines"])
    return "群刊排版失败（%s）：%s" % (provider, rendered.get("error") or "未知错误")


def health_check(_event: Any = None) -> Dict[str, Any]:
    """健康检查：组件可服务（不依赖外部状态，排版可用性由调用方按需探测）。"""
    return {"ok": True, "component": "editor_py", "app_revision": APP_REVISION}


# --------------------------------------------------------------------------------------
# 暴露给其它组件/管理面的方法（跨进程 plugin.call 的被调方）
# --------------------------------------------------------------------------------------

def _exposed_render_digest(request: Dict[str, Any]) -> Dict[str, Any]:
    """编辑插件的包摘要（§6.1「核对编辑插件的包摘要」）：sha256(标题 + 条目)。

    输入 ``{title, items}``（与交给排版器的稿件同形）；摘要**只依赖稿件**，与排版实现无关，
    因此「固定同一份草稿先后交给两个排版器」时，摘要必须一致。
    """
    params = (request or {}).get("params") or {}
    return render_digest(params.get("title"), params.get("items"))


def _exposed_latest_draft(_request: Dict[str, Any]) -> Dict[str, Any]:
    """返回最新一期草稿（与 WebUI 预览读的磁盘文件是同一份内容）。"""
    if _LATEST_DRAFT is not None:
        return dict(_LATEST_DRAFT)
    loaded = _read_json(_draft_path())
    return loaded if loaded is not None else {"ok": False, "error": "尚无草稿"}


# --------------------------------------------------------------------------------------
# 主链路步骤：知识 → 排版 → 草稿 → 发刊
# --------------------------------------------------------------------------------------

def _fetch_group_knowledge(api: Any, group_id: Any, keyword: str) -> Tuple[List[Dict[str, str]], str]:
    """经引擎 action knowledge_list 取本群词条（§6.1；权限 read_group_knowledge）。

    失败不抛：知识不可用视为空刊，错误文本随草稿记录，发刊动作照常发出。
    """
    knowledge_list = getattr(api, "knowledge_list", None)
    if not callable(knowledge_list):
        return [], "editor api 未提供 knowledge_list"
    try:
        resp = knowledge_list(group_id, query=keyword, limit=KNOWLEDGE_LIMIT)
    except Exception as e:  # noqa: BLE001 - action 失败是一种业务结果，不是插件崩溃
        return [], "%s: %s" % (type(e).__name__, e)
    if not isinstance(resp, dict) or not resp.get("ok"):
        error = resp.get("error") if isinstance(resp, dict) else None
        return [], str(error or "knowledge_list 返回 not ok")
    raw_items = resp.get("items") or []
    if not isinstance(raw_items, list):
        return [], "knowledge_list.items 不是数组"
    items = [_clean_item(item) for item in raw_items if isinstance(item, dict)]
    items = [item for item in items if item["term"]][:MAX_ITEMS]
    return items, ""


def _render_draft(api: Any, provider: str, draft: Dict[str, Any]) -> Dict[str, Any]:
    """经跨进程 plugin.call 把稿件交给排版器（§6.3 绑定；渲染器只拿到稿件本身）。"""
    comm_api = getattr(api, "plugin", None)
    if not callable(getattr(comm_api, "call", None)):
        return {"ok": False, "error": "editor api 未提供 plugin.call", "lines": []}
    try:
        value = comm_api.call(provider, RENDER_METHOD, draft, timeout=10000)
    except Exception as e:  # noqa: BLE001 - 跨进程排版失败是一种业务结果，不杀本组件
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "lines": []}
    if not isinstance(value, dict) or not isinstance(value.get("lines"), list):
        return {"ok": False, "error": "排版返回不符合 {lines} 契约", "lines": []}
    return {"ok": True, "provider": provider, "lines": [str(line) for line in value["lines"]]}


def _save_draft(draft: Dict[str, Any], provider: str, rendered: Dict[str, Any]) -> Dict[str, Any]:
    """把草稿（标题+条目+排版结果）落组件 data/，返回同一条记录。"""
    summary = render_digest(draft["title"], draft["items"])
    record: Dict[str, Any] = {
        "schema": DRAFT_SCHEMA,
        "app_revision": APP_REVISION,
        "title": summary["title"],
        "items": summary["items"],
        "layout": {"service": LAYOUT_SERVICE, "major": LAYOUT_SERVICE_MAJOR,
                   "method": RENDER_METHOD, "provider": provider},
        "lines": rendered.get("lines") or [],
        "digest": summary["sha256"],
        "rendered_at": round(time.time(), 3),
    }
    if not rendered.get("ok"):
        record["layout_error"] = str(rendered.get("error") or "")
    global _LATEST_DRAFT
    _LATEST_DRAFT = dict(record)
    data_dir = _data_dir()
    if data_dir:
        archive_dir = os.path.join(data_dir, DRAFTS_DIR)
        try:
            os.makedirs(archive_dir, exist_ok=True)
            archive = os.path.join(archive_dir, summary["sha256"][:16] + ".json")
            _write_json(_draft_path(), record)
            _write_json(archive, record)
        except OSError:
            # 草稿落盘失败不影响发刊动作，但记录里如实标注
            record["draft_persist_error"] = "无法写入组件 data/ 目录"
    return record


# --------------------------------------------------------------------------------------
# 纯函数：稿件清洗 / 包摘要 / 绑定解析
# --------------------------------------------------------------------------------------

def render_digest(title: Any, items: Any) -> Dict[str, Any]:
    """编辑插件的包摘要：sha256 over 规范化 JSON（标题 + 条目，排序键、UTF-8）。

    规范化与排版实现、渲染结果无关——这是「可替换排版器」验收的同一把尺
    （§6.1：固定同一份草稿先后交给两个排版器并核对包摘要）。
    """
    clean_items = [_clean_item(item) for item in items] if isinstance(items, list) else []
    clean_title = _as_text(title)
    canonical = json.dumps({"title": clean_title, "items": clean_items},
                           sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {"ok": True, "algorithm": "sha256", "canonical": "json-utf8-sort-keys",
            "sha256": hashlib.sha256(canonical).hexdigest(),
            "title": clean_title, "items": clean_items}


def _clean_item(item: Any) -> Dict[str, str]:
    """条目清洗：只保留契约字段 term/meaning（字符串），截断到合理长度。"""
    source = item if isinstance(item, dict) else {}
    return {"term": _as_text(source.get("term"), 120), "meaning": _as_text(source.get("meaning"), 400)}


def _as_text(value: Any, limit: int = 120) -> str:
    if isinstance(value, str):
        return value[:limit]
    if value is None or isinstance(value, (bool, float, int)):
        return "" if value is None else str(value)[:limit]
    return str(value)[:limit]


def _layout_provider() -> str:
    """排版提供方：部署期绑定文件 data/binding.json > 应用清单默认 layout_ts。"""
    binding = _read_json(os.path.join(_data_dir(), "binding.json")) or {}
    provider = _as_text(binding.get("provider"), 64).strip()
    return provider or DEFAULT_LAYOUT_PROVIDER


def _data_dir() -> str:
    env_data = _STARTUP.get("data_dir") or os.environ.get("FLOWERIE_DATA_DIR") or ""
    if env_data:
        return str(env_data)
    return os.path.join(os.getcwd(), "data")


def _draft_path() -> str:
    return os.path.join(_data_dir(), DRAFT_FILE)


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)
