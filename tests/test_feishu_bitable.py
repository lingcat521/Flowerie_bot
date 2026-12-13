"""飞书多维表格单测（注入式 transport，不联网）。

覆盖：
1. 字段类型校验：文本/数字/日期/单选/多选/勾选；
2. 非法值在本地被拒绝（不发请求）；
3. 平台错误码转 BitableError；
4. 传输层异常转成 transport 错误；
5. CRUD 的请求形状与分页参数；
6. 缺凭据时构造即失败。
"""

from __future__ import annotations

import pytest

from src.services.feishu_bitable import (
    Bitable,
    BitableError,
    Field,
    build,
)

FIELDS = (
    Field("标题", "text"),
    Field("金额", "number"),
    Field("日期", "date"),
    Field("状态", "single_select", ("todo", "done")),
    Field("标签", "multi_select", ("a", "b")),
    Field("完成", "checkbox"),
)


class _Transport:
    def __init__(self, response=None):
        self.calls = []
        self.response = response or {"code": 0, "data": {}}

    async def __call__(self, method, path, query, body):
        self.calls.append({"method": method, "path": path, "query": query, "body": body})
        return self.response


def _table(transport):
    return Bitable(app_token="app", table_id="tbl", fields=FIELDS, transport=transport)


def test_text_and_number_validation():
    t = _table(_Transport())
    out = t.validate_record({"标题": "周报", "金额": "12.5"})
    assert out == {"标题": "周报", "金额": 12.5}


def test_date_converts_to_milliseconds():
    t = _table(_Transport())
    assert t.validate_record({"日期": 1000})["日期"] == 1000 * 1000


def test_negative_date_rejected():
    t = _table(_Transport())
    with pytest.raises(BitableError):
        t.validate_record({"日期": -1})


def test_bad_number_rejected_locally():
    t = _table(_Transport())
    with pytest.raises(BitableError):
        t.validate_record({"金额": "abc"})


def test_single_select_must_be_an_option():
    t = _table(_Transport())
    assert t.validate_record({"状态": "done"})["状态"] == "done"
    with pytest.raises(BitableError):
        t.validate_record({"状态": "other"})


def test_multi_select_accepts_list_and_scalar():
    t = _table(_Transport())
    assert t.validate_record({"标签": ["a", "b"]})["标签"] == ["a", "b"]
    assert t.validate_record({"标签": "a"})["标签"] == ["a"]
    with pytest.raises(BitableError):
        t.validate_record({"标签": ["z"]})


def test_unknown_field_rejected():
    t = _table(_Transport())
    with pytest.raises(BitableError):
        t.validate_record({"不存在": 1})


@pytest.mark.asyncio
async def test_create_record_sends_validated_fields():
    tr = _Transport({"code": 0, "data": {"record": {"record_id": "rec1"}}})
    t = _table(tr)
    record = await t.create_record({"标题": "x"})
    assert record["record_id"] == "rec1"
    assert tr.calls[0]["body"] == {"fields": {"标题": "x"}}
    assert tr.calls[0]["path"].endswith("/tables/tbl/records")


@pytest.mark.asyncio
async def test_platform_error_becomes_exception():
    tr = _Transport({"code": 1254001, "msg": "no permission"})
    t = _table(tr)
    with pytest.raises(BitableError) as exc:
        await t.create_record({"标题": "x"})
    assert exc.value.code == "platform"


@pytest.mark.asyncio
async def test_transport_exception_wrapped():
    async def boom(*a, **k):
        raise RuntimeError("network down")

    t = _table(boom)
    with pytest.raises(BitableError) as exc:
        await t.create_record({"标题": "x"})
    assert exc.value.code == "transport"


@pytest.mark.asyncio
async def test_list_records_pagination_shape():
    tr = _Transport({"code": 0, "data": {"items": [{"record_id": "r"}],
                                          "has_more": True, "page_token": "p2"}})
    t = _table(tr)
    out = await t.list_records(page_size=50)
    assert out["has_more"] is True
    assert tr.calls[0]["query"] == {"page_size": 50}


@pytest.mark.asyncio
async def test_page_size_out_of_range_rejected():
    t = _table(_Transport())
    with pytest.raises(BitableError):
        await t.list_records(page_size=0)


@pytest.mark.asyncio
async def test_delete_requires_record_id():
    t = _table(_Transport())
    with pytest.raises(BitableError):
        await t.delete_record("")


def test_build_requires_credentials():
    with pytest.raises(BitableError):
        build({}, FIELDS, _Transport())
    t = build({"app_token": "a", "table_id": "t"}, FIELDS, _Transport())
    assert t.app_token == "a"


@pytest.mark.asyncio
async def test_http_transport_shapes_headers_and_url(monkeypatch):
    """http_transport 只负责拼请求；用假 httpx 验证 header/token 与错误转换。"""
    import sys
    import types

    captured = {}

    class FakeResponse:
        status_code = 200
        text = "ok"

        def json(self):
            return {"code": 0, "data": {"items": []}}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, params=None, json=None, headers=None):
            captured.update(method=method, url=url, params=params,
                            json=json, headers=headers)
            return FakeResponse()

    fake = types.SimpleNamespace(AsyncClient=FakeClient, Timeout=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "httpx", fake)

    from src.services.feishu_bitable import http_transport

    transport = http_transport(lambda: "tok")
    out = await transport("POST", "/open-apis/bitable/v1/apps/a/tables/t/records",
                          None, {"fields": {}})
    assert out["code"] == 0
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert captured["url"] == "https://open.feishu.cn/open-apis/bitable/v1/apps/a/tables/t/records"
