"""OneBot 实现（网关）只读探测 —— design.md §4「实现探测」。

**只读**：本模块只调用查询类动作，绝不调用任何写动作：
- OneBot 11：`get_version_info` / `get_login_info`
- OneBot 12：`get_version` / `get_status` / `get_supported_actions`

I/O 注入式（与 `src/transport/transports.py` 同一套思路）：
- `http_post(endpoint, json=...)`：HTTP 通道，第一个参数是动作名（endpoint），
  由注入方负责拼 base_url 与鉴权（典型用法：`functools.partial` 绑定 HTTPTransport 的 poster）；
  返回**原始响应信封** dict，既可以是 OB11/OB12 的 `{status, retcode, data}`，
  也可以是传输归一化后的 `{ok, data, error}`（与 `TransportContract.request` 的返回对齐）。
- `ws_request(action, params=None)`：WS 通道，语义与 `TransportContract.request` 完全一致，
  返回 `{ok, data, error}`。
- 二者**至少注入一个**；同时注入时优先用 ws_request（WS 一般是主通道）。

证据等级（沿用 capabilities.py 的「状态显式」原则，unknown 不当 unsupported）：
- `verified`：判定实现身份与自身账号身份所需的探测都拿到了数据；
- `partial`：部分探测成功（例如 OB12 探测时没有事件可拿 self —— 协议如此，不是实现不支持）；
- `unknown`：所有探测都失败/超时。

拿不到的字段一律标 `[UNKNOWN]`：**不猜测实现名**（impl_name 只能来自网关自报）。
探测永不抛异常：任何 I/O/解析失败都进 notes 并降级证据等级，由调用方决定如何登记。

证据来源标注：[DOC] OneBot 11/12 官方规范；[FIXTURE] 测试回放数据；[UNKNOWN] 无证据。
"""
import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class EvidenceLevel:
    """探测证据等级（写法对齐 capabilities.py 的 CapState）。"""

    VERIFIED = "verified"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    ALL = (VERIFIED, PARTIAL, UNKNOWN)


class Quirk:
    """识别出的已知实现/协议特性提示（写进 report.quirks，供兼容表登记）。"""

    # OB11 协议级：事件没有统一 id 字段（[DOC] OB11 事件靠 post_type/message_id 等各自的字段）
    NO_UNIFIED_EVENT_ID = "no_unified_event_id"
    # OB11：get_version_info 不可用（失败/超时/非 0 retcode）
    GET_VERSION_INFO_UNAVAILABLE = "get_version_info_unavailable"
    # OB11：get_version_info 成功但没上报任何实现名字段
    IMPL_NAME_NOT_REPORTED = "impl_name_not_reported"
    # OB11：get_login_info 不可用 → 拿不到 self_identity
    GET_LOGIN_INFO_UNAVAILABLE = "get_login_info_unavailable"
    # OB12：self 只能从事件里来，探测时无事件 → self_identity={}
    SELF_REQUIRES_EVENT = "self_requires_event"
    # OB12：get_supported_actions 不可用 → supported_actions=[]
    SUPPORTED_ACTIONS_UNAVAILABLE = "supported_actions_unavailable"
    # OB12：get_version 不可用
    GET_VERSION_UNAVAILABLE = "get_version_unavailable"


# OB11 get_version_info 的实现名字段，各实现不一（[DOC] 规范是 app_name/app_version；
# NapCat 用 impl_name/version；onebots 用 impl_name/impl_version）——逐键兜底，不猜。
_OB11_NAME_KEYS = ("impl_name", "app_name", "name", "bot_name")
_OB11_VERSION_KEYS = ("impl_version", "app_version", "version")

# OB12 get_version 的字段（[DOC] action get_version：data = {name, version, protocol_version?}）。
_OB12_NAME_KEYS = ("name", "impl_name")
_OB12_VERSION_KEYS = ("version", "impl_version")

_UNKNOWN = "[UNKNOWN]"

#: 注入式的传输函数签名（duck typing，不引入具体类型）
HttpPostFn = Callable[..., Any]
WsRequestFn = Callable[..., Any]


@dataclass
class ImplementationReport:
    """一次实现探测的结果。`[UNKNOWN]` = 探测不到、不猜测。"""

    impl_name: str = _UNKNOWN
    impl_version: str = _UNKNOWN
    protocol: str = ""                       # "onebot11" | "onebot12"
    protocol_version: str = _UNKNOWN         # "11" / "12"，网关自报优先
    self_identity: Dict[str, Any] = field(default_factory=dict)
    supported_actions: List[str] = field(default_factory=list)
    quirks: List[str] = field(default_factory=list)
    evidence_level: str = EvidenceLevel.UNKNOWN
    notes: List[str] = field(default_factory=list)
    probed_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "impl_name": self.impl_name,
            "impl_version": self.impl_version,
            "protocol": self.protocol,
            "protocol_version": self.protocol_version,
            "self_identity": dict(self.self_identity),
            "supported_actions": list(self.supported_actions),
            "quirks": list(self.quirks),
            "evidence_level": self.evidence_level,
            "notes": list(self.notes),
            "probed_at": self.probed_at,
        }


_PROTOCOL_ALIASES = {
    "onebot11": "onebot11", "11": "onebot11", "ob11": "onebot11", "onebot_v11": "onebot11",
    "onebot12": "onebot12", "12": "onebot12", "ob12": "onebot12", "onebot_v12": "onebot12",
}


async def probe(protocol: str, *, http_post: Optional[HttpPostFn] = None,
                ws_request: Optional[WsRequestFn] = None,
                timeout: float = 8.0) -> ImplementationReport:
    """只读探测当前网关实现，返回 ImplementationReport（**永不抛异常**）。

    :param protocol: "onebot11" | "onebot12"（兼容 "11"/"ob11" 等小写别名）
    :param http_post: HTTP 通道，`async http_post(endpoint, json=frame) -> 信封 dict`
    :param ws_request: WS 通道，`async ws_request(action, params=None) -> {ok,data,error}`
    :param timeout: 单个动作的超时秒数
    :raises ValueError: 仅当 protocol 不认识（参数错误，不是探测失败）
    """
    norm = _PROTOCOL_ALIASES.get(str(protocol or "").strip().lower())
    if norm is None:
        raise ValueError("未知协议: %r（支持：%s）" % (protocol, sorted(set(_PROTOCOL_ALIASES))))
    report = ImplementationReport(
        protocol=norm,
        protocol_version="11" if norm == "onebot11" else "12",
        probed_at=time.time(),
    )
    if http_post is None and ws_request is None:
        report.notes.append("未注入任何传输（http_post/ws_request 均为空），无法探测 [UNKNOWN]")
        logger.warning("implementation_probe protocol=%s no transport injected", norm)
        return report
    if norm == "onebot11":
        await _probe_ob11(report, http_post=http_post, ws_request=ws_request, timeout=timeout)
    else:
        await _probe_ob12(report, http_post=http_post, ws_request=ws_request, timeout=timeout)
    logger.info("implementation_probe protocol=%s impl=%s evidence=%s quirks=%s",
                norm, report.impl_name, report.evidence_level, ",".join(report.quirks) or "-")
    return report


def detect_self_from_event(event: Any) -> Optional[Dict[str, Any]]:
    """从一帧事件里提取 self 身份（OB12 的 `self.platform` / `self.user_id`）。

    OB11 事件**没有** self 字段：自身账号身份靠 `get_login_info`（见 probe()）
    或连接级绑定（一个连接对应一个账号时不歧义），所以本函数对 OB11 事件恒返回 None。
    这不是缺陷，是协议差异（[DOC] OB12 event.md 的 self 段）。

    :return: `{"platform": str, "user_id": str}`（去掉缺失项）；无 self 段或 event 不是 dict → None
    """
    if not isinstance(event, dict):
        return None
    self_obj = event.get("self")
    if not isinstance(self_obj, dict):
        return None
    platform, user_id = self_obj.get("platform"), self_obj.get("user_id")
    if platform is None and user_id is None:
        return None
    identity: Dict[str, Any] = {}
    if platform is not None:
        identity["platform"] = str(platform)
    if user_id is not None:
        identity["user_id"] = str(user_id)
    return identity


# ---------------------------------------------------------------- 内部实现
async def _call(fn: Callable[..., Any], *args: Any, timeout: float, **kwargs: Any) -> Any:
    """调用注入函数：兼容同步/异步返回；异步结果整体套超时。"""
    result = fn(*args, **kwargs)
    if asyncio.iscoroutine(result) or asyncio.isfuture(result):
        return await asyncio.wait_for(result, timeout)
    return result


async def _fetch_action(action: str, params: Optional[Dict[str, Any]], *,
                        http_post: Optional[HttpPostFn], ws_request: Optional[WsRequestFn],
                        timeout: float) -> Tuple[Any, Optional[str]]:
    """发一个只读动作，返回 (data, error)。error 非 None 即失败（含超时），绝不抛。"""
    frame = {"action": action, "params": dict(params or {}), "echo": "probe-%s" % action}
    try:
        if ws_request is not None:
            raw = await _call(ws_request, action, params, timeout=timeout)
        elif http_post is not None:
            raw = await _call(http_post, action, json=frame, timeout=timeout)
        else:
            return None, "no transport injected"
    except asyncio.TimeoutError:
        return None, "TimeoutError: %s 超时（%.1fs）" % (action, timeout)
    except Exception as exc:  # noqa: BLE001 - 探测契约：任何失败都降级，不抛给调用方
        return None, "%s: %s" % (type(exc).__name__, exc)
    return _read_response(raw)


def _read_response(raw: Any) -> Tuple[Any, Optional[str]]:
    """从响应里取 (data, error)。兼容两种信封：
    - 传输归一化：`{"ok": bool, "data": ..., "error": ...}`（TransportContract.request）
    - OB11/OB12 原始信封：`{"status": "ok", "retcode": 0, "data": ...}`
    """
    if not isinstance(raw, dict):
        return None, "响应不是 dict: %s" % type(raw).__name__
    if "ok" in raw:
        if raw.get("ok"):
            return raw.get("data"), None
        return None, str(raw.get("error") or "action failed")
    status, retcode = raw.get("status"), raw.get("retcode")
    if status in (None, "ok") and retcode in (None, 0):
        return raw.get("data"), None
    return None, "retcode=%s status=%s" % (retcode, status)


def _first_str(data: Any, keys: Tuple[str, ...]) -> Optional[str]:
    """逐键兜底取第一个非空标量（int 也接受 → 外部 ID 按字符串处理，见 design.md §1）。"""
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if value is None:
            continue
        if isinstance(value, (str, int, float)):
            text = str(value).strip()
            if text:
                return text
    return None


async def _gather_actions(actions: List[Tuple[str, Dict[str, Any]]], *,
                          http_post: Optional[HttpPostFn], ws_request: Optional[WsRequestFn],
                          timeout: float) -> List[Tuple[Any, Optional[str]]]:
    """并发探测多个动作；每个动作自身已吞异常，gather 再加一层保险。"""
    coros = [_fetch_action(a, p, http_post=http_post, ws_request=ws_request, timeout=timeout)
             for a, p in actions]
    results = await asyncio.gather(*coros, return_exceptions=True)
    out: List[Tuple[Any, Optional[str]]] = []
    for result in results:
        if isinstance(result, BaseException):  # 双保险：_fetch_action 不该抛，但绝不冒泡
            out.append((None, "%s: %s" % (type(result).__name__, result)))
        else:
            out.append(result)
    return out


def _note(report: ImplementationReport, action: str, err: Optional[str]) -> None:
    if err:
        report.notes.append("%s 失败：%s [UNKNOWN]" % (action, err))


async def _probe_ob11(report: ImplementationReport, *, http_post: Optional[HttpPostFn],
                      ws_request: Optional[WsRequestFn], timeout: float) -> None:
    """OB11：get_version_info + get_login_info（并发，逐字段兜底）。"""
    # 协议级 quirk：OB11 事件没有统一 id（[DOC]），先登记，供兼容表使用
    report.quirks.append(Quirk.NO_UNIFIED_EVENT_ID)
    (version_data, version_err), (login_data, login_err) = await _gather_actions(
        [("get_version_info", {}), ("get_login_info", {})],
        http_post=http_post, ws_request=ws_request, timeout=timeout)
    _note(report, "get_version_info", version_err)
    _note(report, "get_login_info", login_err)

    version_ok = False
    if version_data is None:
        report.quirks.append(Quirk.GET_VERSION_INFO_UNAVAILABLE)
    else:
        version_ok = True
        name = _first_str(version_data, _OB11_NAME_KEYS)
        version = _first_str(version_data, _OB11_VERSION_KEYS)
        protocol_version = _first_str(version_data, ("protocol_version",))
        if name:
            report.impl_name = name
        else:
            report.quirks.append(Quirk.IMPL_NAME_NOT_REPORTED)
            report.notes.append("get_version_info 未上报实现名（候选键 %s），不猜测 [UNKNOWN]"
                                % "/".join(_OB11_NAME_KEYS))
        if version:
            report.impl_version = version
        if protocol_version:
            report.protocol_version = protocol_version

    login_ok = False
    if login_data is None:
        report.quirks.append(Quirk.GET_LOGIN_INFO_UNAVAILABLE)
        report.notes.append("self_identity 为空：OB11 无 self 事件段且 get_login_info 不可用 [UNKNOWN]")
    else:
        user_id = login_data.get("user_id") if isinstance(login_data, dict) else None
        nickname = login_data.get("nickname") if isinstance(login_data, dict) else None
        if user_id is not None:
            # OB11 的 user_id 是 int；外部 ID 一律不透明字符串（design.md §1）
            report.self_identity["user_id"] = str(user_id).strip()
            login_ok = True
        if nickname is not None and str(nickname).strip():
            report.self_identity["nickname"] = str(nickname).strip()
        # OB11 get_login_info 不含 platform：不猜，显式标 [UNKNOWN]
        report.self_identity["platform"] = _UNKNOWN
        report.notes.append("OB11 get_login_info 不含 platform，self_identity.platform 标 [UNKNOWN] [DOC]")

    # verified 要求「实现身份 + 账号身份」都认定：impl_name 拿不到 → 只能 partial（不猜实现名）
    name_resolved = report.impl_name != _UNKNOWN
    if version_ok and login_ok and name_resolved:
        report.evidence_level = EvidenceLevel.VERIFIED
    elif version_ok or login_ok:
        report.evidence_level = EvidenceLevel.PARTIAL
    else:
        report.evidence_level = EvidenceLevel.UNKNOWN
    # supported_actions 是 OB12 的概念；OB11 没有动作清单接口，保持空（不编造）
    report.notes.append("OB11 无 get_supported_actions 协议接口，supported_actions 保持空 [DOC]")


async def _probe_ob12(report: ImplementationReport, *, http_post: Optional[HttpPostFn],
                      ws_request: Optional[WsRequestFn], timeout: float) -> None:
    """OB12：get_version + get_status + get_supported_actions（并发）。

    OB12 的 self 只在**事件**里（self.platform/self.user_id）——探测是主动动作、
    没有事件可拿，所以 self_identity={}，证据等级上限 partial（协议如此，非实现不支持）。
    """
    (version_data, version_err), (_status_data, status_err), (actions_data, actions_err) = \
        await _gather_actions(
            [("get_version", {}), ("get_status", {}), ("get_supported_actions", {})],
            http_post=http_post, ws_request=ws_request, timeout=timeout)
    _note(report, "get_version", version_err)
    _note(report, "get_status", status_err)
    _note(report, "get_supported_actions", actions_err)

    version_ok = False
    if version_data is None:
        report.quirks.append(Quirk.GET_VERSION_UNAVAILABLE)
    else:
        version_ok = True
        name = _first_str(version_data, _OB12_NAME_KEYS)
        version = _first_str(version_data, _OB12_VERSION_KEYS)
        protocol_version = _first_str(version_data, ("protocol_version",))
        if name:
            report.impl_name = name
        else:
            report.quirks.append(Quirk.IMPL_NAME_NOT_REPORTED)
            report.notes.append("get_version 未上报实现名（候选键 %s），不猜测 [UNKNOWN]"
                                % "/".join(_OB12_NAME_KEYS))
        if version:
            report.impl_version = version
        if protocol_version:
            report.protocol_version = protocol_version

    if actions_data is None:
        report.quirks.append(Quirk.SUPPORTED_ACTIONS_UNAVAILABLE)
        report.notes.append("supported_actions 为空：get_supported_actions 不可用（动作清单未知 ≠ 不支持）[UNKNOWN]")
    else:
        actions = actions_data.get("actions") if isinstance(actions_data, dict) else None
        if actions is None and isinstance(actions_data, (list, tuple)):
            actions = list(actions_data)  # 少数实现直接回动作数组
        if isinstance(actions, (list, tuple)):
            report.supported_actions = sorted({str(a) for a in actions if a is not None})
        else:
            report.quirks.append(Quirk.SUPPORTED_ACTIONS_UNAVAILABLE)
            report.notes.append("get_supported_actions 返回里没有 actions 列表，supported_actions 保持空 [UNKNOWN]")

    if not report.self_identity:
        report.quirks.append(Quirk.SELF_REQUIRES_EVENT)
        report.notes.append("OB12 self 来自事件（self.platform/self.user_id），探测时无事件 → "
                            "self_identity={}，证据等级上限 partial [DOC]")

    any_ok = version_ok or actions_data is not None or _status_data is not None
    if any_ok:
        # self 拿不到 → 封顶 partial（verified 需要事件流，见 detect_self_from_event）
        report.evidence_level = EvidenceLevel.PARTIAL
    else:
        report.evidence_level = EvidenceLevel.UNKNOWN
