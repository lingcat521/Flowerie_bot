"""Exercise real multipart and browser form semantics on the WebUI routes."""
import io
import json
import warnings
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from src.services.webui_render.platform_services import app_get, get_business_services
from tests.test_web_ui_panel import _make_stack


@pytest.fixture
def server(tmp_path):
    _, repo, _, instance = _make_stack(str(tmp_path))
    try:
        yield instance
    finally:
        repo.close()


@pytest.fixture
async def client(server):
    async with TestClient(TestServer(server.build_app())) as http:
        http.session.headers["Authorization"] = "Bearer " + server._issue_token()
        yield http


def test_webui_server_lookup(server):
    with warnings.catch_warnings():
        warnings.simplefilter("error", web.NotAppKeyWarning)
        app = server.build_app()
    server._business_repository = object()
    for state in (app, {"webui_server": server}):
        request = SimpleNamespace(app=state)
        assert app_get(request, "webui_server") is server
        assert get_business_services(request).repository is server._business_repository


async def test_knowledge_checkbox_last_value(client, server):
    key = "MEME_LEARNING_ENABLED"
    for values, expected in [(["false", "true"], "true"), (["false"], "false")]:
        response = await client.post("/panel/knowledge/config", data=[(key, v) for v in values],
                                     allow_redirects=False)
        assert response.status == 302
        assert server.config_service.repository.get_config(key).lower() == expected


async def test_plugin_without_permissions(client, server):
    enable = AsyncMock(return_value=(True, "ok"))
    server._plugin_manager = SimpleNamespace(enable=enable)
    response = await client.post("/panel/plugins/enable", data={"id": "old"}, allow_redirects=False)
    assert response.status == 302
    enable.assert_awaited_once_with("old", approved_permissions=[])


@pytest.mark.parametrize("enabled", [True, False])
async def test_mcp_unchecked_fields(client, server, enabled):
    data = {"mcp_action": "save", "mcp_name": "alpha", "mcp_url": "https://example.org/mcp"}
    if enabled:
        data["mcp_enabled"] = "1"
    response = await client.post("/panel/mcp/edit", data=data, allow_redirects=False)
    assert response.status == 302
    assert server._read_mcp_servers()[0]["enabled"] is enabled


@pytest.mark.parametrize("action,index", [("toggle", "3"), ("delete", "0"), ("save", "3")])
async def test_stale_mcp_form_does_not_change_other_servers(client, server, action, index):
    existing = [{"name": "other", "url": "https://other.example/mcp"}]
    server.config_service.repository.set_config("MCP_SERVERS", json.dumps(existing))
    data = {"mcp_action": action, "mcp_index": index, "mcp_original_name": "removed",
            "mcp_name": "edited", "mcp_url": "https://edited.example/mcp",
            "mcp_enabled": "1", "mcp_auth_clear": "1"}
    response = await client.post("/panel/mcp/edit", data=data, allow_redirects=False)
    assert response.status == 302 and "err=1" in response.headers["Location"]
    assert server._read_mcp_servers() == existing


async def test_mcp_legacy_tools_and_url_in_editor(client, server):
    existing = [{"name": "old", "url": "https://example.org/mcp?a=1&b=2", "tools": "echo,lookup"}]
    server.config_service.repository.set_config("MCP_SERVERS", json.dumps(existing))
    card = await (await client.get("/panel?cat=MCP")).text()
    editor = await (await client.get("/panel?cat=MCP&edit=0")).text()
    assert 'value="echo,lookup"' in editor
    assert "a=1&amp;b=2" in card
    assert 'name="mcp_original_name" value="old"' in editor and 'name="mcp_original_name" value="old"' in card


async def test_mcp_duplicate_rename(client, server):
    existing = [{"name": n, "url": f"https://{n}.example/mcp"} for n in ("first", "second")]
    server.config_service.repository.set_config("MCP_SERVERS", json.dumps(existing))
    data = {"mcp_action": "save", "mcp_index": "0", "mcp_name": "second",
            "mcp_url": existing[0]["url"], "mcp_enabled": "1", "mcp_auth_clear": "1"}
    response = await client.post("/panel/mcp/edit", data=data, allow_redirects=False)
    assert "err=1" in response.headers["Location"]
    assert server._read_mcp_servers() == existing


async def test_background_upload_above_one_mib(client):
    stream = io.BytesIO()
    Image.new("RGB", (800, 600)).save(stream, "PNG", compress_level=0)
    form = FormData()
    form.add_field("bg_image", stream.getvalue(), filename="test.png")
    response = await client.post("/panel/appearance", data=form, allow_redirects=False)
    assert response.status == 302 and "err=1" not in response.headers["Location"]
    assert await (await client.get("/panel/background")).read() == stream.getvalue()


async def test_plugin_zip_above_one_mib(client, server):
    install = Mock(return_value=(True, "ok"))
    server._plugin_manager = SimpleNamespace(install_upload=install)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("resource.bin", bytes(1024**2))
    form = FormData()
    form.add_field("plugin_file", stream.getvalue(), filename="legacy.zip")
    response = await client.post("/panel/plugins/upload", data=form, allow_redirects=False)
    assert response.status == 302
    install.assert_called_once_with(stream.getvalue(), filename="legacy.zip")


def test_failed_background_replace_keeps_original(server, monkeypatch):
    import os
    original = b"GIF89a" + bytes(10)
    assert server._save_background_image(original, "old.gif")[0]
    path = server._background_path()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("write failed")))
    assert not server._save_background_image(b"GIF89a" + bytes(20), "new.gif")[0]
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


async def test_mcp_edit_retains_inherited_defaults(client, server):
    repo = server.config_service.repository
    repo.set_config("MCP_ALLOWED_TOOLS", "echo,lookup")
    repo.set_config("MCP_TIMEOUT", "26")
    repo.set_config("MCP_SERVERS", '[{"name":"old","url":"https://example.org/mcp"}]')
    editor = await (await client.get("/panel?cat=MCP&edit=0")).text()
    assert 'value="echo,lookup"' in editor and 'value="26"' in editor
    data = {"mcp_action": "save", "mcp_index": "0", "mcp_name": "renamed",
            "mcp_url": "https://example.org/mcp", "mcp_tools": "echo,lookup",
            "mcp_timeout": "26", "mcp_enabled": "1"}
    response = await client.post("/panel/mcp/edit", data=data, allow_redirects=False)
    assert response.status == 302
    row = server._read_mcp_servers()[0]
    assert row["name"] == "renamed" and "allowed_tools" not in row and "timeout" not in row
