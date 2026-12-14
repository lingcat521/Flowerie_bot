"""Feishu Bitable (multi-dimensional table) access with strict field validation.

Transport is injected so the whole module is testable without a tenant token:
production passes an httpx-backed callable, tests pass a recorder. Field types
are validated locally before the request goes out, so a bad value is reported as
a local validation error instead of an opaque 4xx from the platform.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

#: Supported field types. Anything else is rejected rather than coerced.
FIELD_TYPES = ("text", "number", "date", "single_select", "multi_select", "checkbox")

Transport = Callable[[str, str, Optional[dict], Optional[dict]], Awaitable[dict]]


class BitableError(Exception):
    """Raised for local validation failures and platform errors alike."""

    def __init__(self, message: str, *, code: str = "invalid", status: int = 0):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class Field:
    name: str
    kind: str = "text"
    options: tuple = ()

    def validate(self, value: Any) -> Any:
        """Return the value in platform shape, or raise BitableError."""
        if self.kind not in FIELD_TYPES:
            raise BitableError("unknown field type: %r" % (self.kind,), code="field_type")
        if value is None:
            return None
        if self.kind == "text":
            return str(value)[:2000]
        if self.kind == "number":
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise BitableError("field %s expects a number" % self.name, code="field_value") from None
            if not math.isfinite(number):
                raise BitableError("field %s expects a finite number" % self.name, code="field_value")
            return number
        if self.kind == "date":
            try:
                stamp = float(value)
            except (TypeError, ValueError):
                raise BitableError("field %s expects a unix timestamp" % self.name,
                                   code="field_value") from None
            if not math.isfinite(stamp):
                raise BitableError("field %s expects a finite timestamp" % self.name, code="field_value")
            if stamp < 0:
                raise BitableError("field %s date must be positive" % self.name, code="field_value")
            try:
                return int(stamp * 1000)
            except (OverflowError, ValueError):
                raise BitableError("field %s date out of range" % self.name, code="field_value") from None
        if self.kind == "single_select":
            text = str(value)
            if self.options and text not in self.options:
                raise BitableError("field %s option %r not allowed" % (self.name, text),
                                   code="field_value")
            return text
        if self.kind == "multi_select":
            items = value if isinstance(value, (list, tuple)) else [value]
            out = [str(x) for x in items]
            if self.options:
                bad = [x for x in out if x not in self.options]
                if bad:
                    raise BitableError("field %s options %r not allowed" % (self.name, bad),
                                       code="field_value")
            return out
        # checkbox：显式解析常见布尔表示，不能把字符串 "false"/"0" 当成 True。
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("true", "1", "yes", "on", "是"):
                return True
            if text in ("false", "0", "no", "off", "否", ""):
                return False
        raise BitableError("field %s expects a boolean" % self.name, code="field_value")


@dataclass
class Bitable:
    """One table. Fields are declared up front; writes are validated against them."""

    app_token: str
    table_id: str
    fields: tuple
    transport: Transport

    def field(self, name: str) -> Field:
        for item in self.fields:
            if item.name == name:
                return item
        raise BitableError("unknown field: %r" % (name,), code="field_name")

    def validate_record(self, values: dict) -> dict:
        if not isinstance(values, dict) or not values:
            raise BitableError("record must be a non-empty object", code="record")
        out = {}
        for name, value in values.items():
            cleaned = self.field(name).validate(value)
            if cleaned is not None:
                out[name] = cleaned
        return out

    async def _call(self, method: str, suffix: str, *, body=None, query=None) -> dict:
        path = "/open-apis/bitable/v1/apps/%s/tables/%s%s" % (
            quote(str(self.app_token), safe=""), quote(str(self.table_id), safe=""), suffix)
        try:
            data = await self.transport(method, path, query, body)
        except BitableError:
            raise
        except Exception as exc:  # noqa: BLE001 - 传输层异常统一转成平台错误
            raise BitableError("transport failed: %s: %s" % (type(exc).__name__, exc),
                               code="transport") from exc
        if not isinstance(data, dict):
            raise BitableError("platform returned a non-object payload", code="platform")
        code = data.get("code", 0)
        if code not in (0, None):
            try:
                status = int(code)
            except (TypeError, ValueError):
                status = 0
            raise BitableError(str(data.get("msg") or "platform error"),
                               code="platform", status=status)
        return data

    async def list_records(self, *, page_size: int = 100, page_token: str = "") -> dict:
        try:
            size = int(page_size)
        except (TypeError, ValueError):
            raise BitableError("page_size must be 1..500", code="page_size") from None
        if not 1 <= size <= 500:
            raise BitableError("page_size must be 1..500", code="page_size")
        query = {"page_size": size}
        if page_token:
            query["page_token"] = str(page_token)
        data = await self._call("GET", "/records", query=query)
        payload = (data.get("data") or {})
        return {
            "items": payload.get("items") or [],
            "has_more": bool(payload.get("has_more")),
            "page_token": payload.get("page_token") or "",
        }

    async def create_record(self, values: dict) -> dict:
        fields = self.validate_record(values)
        data = await self._call("POST", "/records", body={"fields": fields})
        return (data.get("data") or {}).get("record") or {}

    async def update_record(self, record_id: str, values: dict) -> dict:
        if not record_id:
            raise BitableError("record_id is required", code="record_id")
        fields = self.validate_record(values)
        safe_id = quote(str(record_id), safe="")
        data = await self._call("PUT", "/records/%s" % safe_id, body={"fields": fields})
        return (data.get("data") or {}).get("record") or {}

    async def delete_record(self, record_id: str) -> bool:
        if not record_id:
            raise BitableError("record_id is required", code="record_id")
        await self._call("DELETE", "/records/%s" % quote(str(record_id), safe=""))
        return True


def build(credentials: dict, fields: tuple, transport: Transport) -> Bitable:
    """Construct from stored credentials; missing pieces fail fast, not silently."""
    app_token = str((credentials or {}).get("app_token") or "").strip()
    table_id = str((credentials or {}).get("table_id") or "").strip()
    if not app_token or not table_id:
        raise BitableError("app_token and table_id are required", code="credentials")
    return Bitable(app_token=app_token, table_id=table_id, fields=tuple(fields),
                   transport=transport)

def http_transport(token_provider, base: str = "https://open.feishu.cn"):
    """构造一个 httpx 传输：每次请求取当前 token，避免长期持有过期凭据。

    token_provider 是同步或异步无参函数，返回 tenant_access_token 字符串。
    这里不做网络调用，只把调用方式收敛成一个可注入对象，便于测试替换。
    """

    async def call(method: str, path: str, query: Optional[dict], body: Optional[dict]) -> dict:
        import inspect

        import httpx

        token = token_provider()
        if inspect.isawaitable(token):
            token = await token
        headers = {"Authorization": "Bearer " + str(token or "")}
        url = base.rstrip("/") + path
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            response = await client.request(method, url, params=query, json=body, headers=headers)
        if response.status_code >= 400:
            raise BitableError(
                "http %d: %s" % (response.status_code, response.text[:200]),
                code="http", status=response.status_code)
        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - 非 JSON 响应统一转平台错误
            raise BitableError("invalid json response: %s" % type(exc).__name__, code="http") from exc
        if not isinstance(payload, dict):
            raise BitableError("platform returned a non-object payload", code="platform")
        return payload

    return call

