"""webui_render 工具：HTML 转义 / ASCII 整数解析 / 敏感配置结构化脱敏。"""

import html as _html
import json as _json


def _esc(s) -> str:
    return _html.escape("" if s is None else str(s))


def parse_ascii_int(value, default=None, *, minimum=None, maximum=None,
                    max_digits: int = 20, allow_negative: bool = False):
    """只接受 ASCII 十进制数字（拒绝 ²/① 等 isdigit 为真但 int() 抛错的字符）。"""
    text = "" if value is None else str(value)
    body = text[1:] if allow_negative and text.startswith("-") else text
    if (not body or len(body) > max_digits or not body.isascii()
            or not body.isdigit()):
        return default
    try:
        number = int(text)
    except ValueError:
        return default
    if minimum is not None and number < minimum:
        return default
    if maximum is not None and number > maximum:
        return default
    return number


_STRUCTURED_SECRET_KEYS = frozenset({"MCP_SERVERS"})
_STRUCTURED_SECRET_FIELDS = ("token", "password", "value")
_REDACTED = "<redacted>"


def is_structured_secret_key(key) -> bool:
    return str(key or "") in _STRUCTURED_SECRET_KEYS


def _redact_structured(item):
    if not isinstance(item, dict):
        return _REDACTED
    out = dict(item)
    for field in _STRUCTURED_SECRET_FIELDS:
        if field in out and out[field] not in (None, "", _REDACTED):
            out[field] = _REDACTED
    auth = out.get("auth")
    if isinstance(auth, dict):
        clean = dict(auth)
        for field in _STRUCTURED_SECRET_FIELDS:
            if field in clean and clean[field] not in (None, "", _REDACTED):
                clean[field] = _REDACTED
        out["auth"] = clean
    return out


def redact_config_value(key, value):
    """MCP_SERVERS 等内嵌凭据的 JSON 配置：展示/API 返回前结构化脱敏（幂等）。"""
    if not is_structured_secret_key(key) or value is None:
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return value
        try:
            data = _json.loads(raw)
        except (TypeError, ValueError):
            return _REDACTED
        if isinstance(data, list):
            return _json.dumps([_redact_structured(x) for x in data],
                               ensure_ascii=False, separators=(",", ":"))
        if isinstance(data, dict):
            return _json.dumps(_redact_structured(data), ensure_ascii=False,
                               separators=(",", ":"))
        return _REDACTED
    if isinstance(value, list):
        return [_redact_structured(x) for x in value]
    if isinstance(value, dict):
        return _redact_structured(value)
    return _REDACTED
