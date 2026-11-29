from unittest.mock import AsyncMock

import httpx
import pytest

from src.plugins import http_action


@pytest.fixture
def mock_http_client(monkeypatch):
    factory = httpx.AsyncClient
    monkeypatch.setattr(http_action, "_check_dns", AsyncMock())

    def install(handler):
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **options: factory(transport=httpx.MockTransport(handler), **options),
        )

    return install


@pytest.mark.parametrize("method", http_action.ALLOWED_METHODS)
async def test_plugin_http_request_reads_response(mock_http_client, method):
    def respond(request):
        assert request.method == method
        assert request.content == (b'{"value":1}' if method in ("POST", "PUT") else b"")
        content = b"" if method == "HEAD" else "花璃".encode()
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=content)

    mock_http_client(respond)
    result = await http_action.plugin_http_request(
        {"method": method, "url": "https://example.com/resource", "json": {"value": 1}},
    )
    assert result["ok"]
    assert result["body"] == ("" if method == "HEAD" else "花璃")
    assert result["content_type"] == "text/plain"


async def test_plugin_http_request_stops_reading_at_limit(mock_http_client):
    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"first"
            yield b"second"
            pytest.fail("Read past the configured response limit")

        async def aclose(self):
            self.closed = True

    body = Body()
    mock_http_client(lambda request: httpx.Response(200, stream=body))
    result = await http_action.plugin_http_request(
        {"url": "https://example.com/resource"}, max_response_bytes=8,
    )
    assert not result["ok"]
    assert result["truncated"]
    assert body.closed
