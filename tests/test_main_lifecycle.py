"""Exercise production main wiring with real stores and isolated network boundaries."""

import asyncio
import socket
from collections import Counter

import httpx
import pytest
from aiohttp import web

import main as app
from src.config import Settings
from src.core.message_router import MessageRouter
from src.plugins.manager import PluginManager
from src.services.daily_digest import DigestStore
from src.services.profile_manager import ProfileStore
from src.services.web_search import WebSearchService
from src.services.web_ui import WebUIServer


@pytest.fixture
def setup_main(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Settings(_env_file=None, DEEPSEEK_API_KEY="test-lifecycle-key", BOT_QQ=10001,
                   WEB_UI_PORT=0, WEB_UI_ENABLED=False, ONLY_REPLY_WHEN_AT=True,
                   STICKER_ENABLED=False, AI_SEARCH_ENABLED=True, MCP_ENABLED=False)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        cfg.WEB_UI_PORT = reservation.getsockname()[1]
    monkeypatch.setattr(app, "load_config", lambda: cfg)
    monkeypatch.setattr(app, "ensure_env_template", lambda: False)
    monkeypatch.setattr(app, "init_logging", lambda **kwargs: None)
    return cfg


@pytest.mark.parametrize("digest,profile,webui", [(False, False, False), (True, False, True), (True, True, True)])
async def test_main_closes_opened_shared_resources_once(setup_main, monkeypatch, digest, profile, webui):
    cfg = setup_main
    cfg.DIGEST_ENABLED, cfg.PROFILE_ENABLED, cfg.WEB_UI_ENABLED = digest, profile, webui
    closed = Counter()
    stores, clients, routers, cards = [], [], [], []

    for cls in (ProfileStore, DigestStore):
        original_init, original_close = cls.__init__, cls.close

        def init(self, *args, _init=original_init, **kwargs):
            _init(self, *args, **kwargs)
            stores.append(self)

        def close(self, _close=original_close):
            closed[id(self)] += 1
            _close(self)

        monkeypatch.setattr(cls, "__init__", init)
        monkeypatch.setattr(cls, "close", close)
    original_search_close = WebSearchService.close

    async def close_search(self):
        closed[id(self)] += 1
        await original_search_close(self)

    monkeypatch.setattr(WebSearchService, "close", close_search)
    original_ui_init = WebUIServer.__init__

    def init_ui(self, *args, **kwargs):
        original_ui_init(self, *args, **kwargs)
        cards.append(self)

    monkeypatch.setattr(WebUIServer, "__init__", init_ui)

    async def run(ws):
        router = ws.message_router
        routers.append(router)
        search = router.ai_tools.search
        search._client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="<html>" + "result " * 100 + "</html>")))
        clients.append(search.client)
        assert "result" in await search._fetch_html("https://search.example.test/")
        tools_store = router.ai_tools.profiles
        tools_store.upsert(123, 456, "member", {"interests": "coffee"})
        assert tools_store.load(123, 456)
        assert (router.profile_service is not None) == profile
        assert router.budget is router.meme_summary.budget
        if profile:
            router.profile_service.store.load(123, 456)
            assert router.profile_service.budget is router.budget
        if digest:
            service = router.plugin_manager.platform_actions.digest
            service.store.save(123, "2026-11-26", "checkpoint")
            assert service.budget is router.budget
        if webui:
            assert cards[0]._search_service_ref is search
        assert router.task_manager.running_count() > 0

    monkeypatch.setattr(app.WebSocketServer, "run", run)
    await app.main()
    assert all(client.is_closed for client in clients)
    assert len(stores) == 1 + int(profile) + int(digest)
    assert all(store._conn is None and closed[id(store)] == 1 for store in stores)
    assert closed[id(routers[0].ai_tools.search)] == 1
    assert routers[0].task_manager.running_count() == 0
    assert all(card._runner is None for card in cards)


@pytest.mark.parametrize("failure", ["router", "plugin", "ws", "cancel"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_main_startup_and_runtime_failures_release_dependencies(
        setup_main, monkeypatch, caplog, failure, cleanup_fails):
    events = []
    routers = []
    marker = RuntimeError("startup-or-runtime-marker")
    original_start, original_stop = MessageRouter.start, MessageRouter.stop
    original_close = WebSearchService.close
    original_plugins_stop = PluginManager.shutdown

    async def router_start(self):
        routers.append(self)
        await original_start(self)
        if failure == "router":
            raise marker

    async def router_stop(self):
        assert not self.ai_client.client.is_closed
        assert self.memory_manager.repository.list_all_notes() == []
        await original_stop(self)
        events.append("router")

    async def plugin_start(self):
        # A partially started plugin may already have scheduled work.
        self._scheduler_task_for_test = asyncio.create_task(asyncio.sleep(3600))
        if failure == "plugin":
            raise marker

    async def plugin_stop(self):
        task = self._scheduler_task_for_test
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await original_plugins_stop(self)
        events.append("plugin")
        if cleanup_fails:
            raise RuntimeError("cleanup-marker")

    async def run(self):
        if failure == "cancel":
            raise asyncio.CancelledError
        raise marker

    async def stop_ws(self):
        events.append("ws")

    async def close_search(self):
        events.append("search")
        await original_close(self)

    monkeypatch.setattr(MessageRouter, "start", router_start)
    monkeypatch.setattr(MessageRouter, "stop", router_stop)
    monkeypatch.setattr(PluginManager, "start_all", plugin_start)
    monkeypatch.setattr(PluginManager, "shutdown", plugin_stop)
    monkeypatch.setattr(app.WebSocketServer, "run", run)
    monkeypatch.setattr(app.WebSocketServer, "shutdown", stop_ws)
    monkeypatch.setattr(WebSearchService, "close", close_search)
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError) as exc:
        await app.main()
    if failure != "cancel":
        assert exc.value is marker
    assert events[0] == "ws"
    assert events.index("router") < events.index("search")
    assert all(router.task_manager.running_count() == 0 for router in routers)
    if failure != "router":
        assert events.index("plugin") < events.index("router")
        assert ("cleanup-marker" in caplog.text) == cleanup_fails


async def test_webui_port_conflict_cleans_runner_and_main_continues(setup_main, monkeypatch):
    cfg = setup_main
    cfg.WEB_UI_ENABLED = True
    blocker = web.AppRunner(web.Application())
    await blocker.setup()
    site = web.TCPSite(blocker, "127.0.0.1", 0)
    await site.start()
    cfg.WEB_UI_PORT = site._server.sockets[0].getsockname()[1]
    original_start = WebUIServer.start
    captured = []

    async def start(self):
        captured.append(self)
        await original_start(self)

    async def run(self):
        assert captured[0]._runner is None and captured[0]._site is None
        await captured[0].stop()

    monkeypatch.setattr(WebUIServer, "start", start)
    monkeypatch.setattr(app.WebSocketServer, "run", run)
    try:
        await app.main()
    finally:
        await blocker.cleanup()
    assert captured[0]._runner is None


async def test_partial_blossom_construction_releases_created_client(setup_main, monkeypatch):
    cfg = setup_main
    cfg.BLOSSOM_MEMORY_ENABLED = True
    cfg.BLOSSOM_MEMORY_EMBEDDING_ENABLED = True
    cfg.BLOSSOM_MEMORY_RERANKER_ENABLED = True
    cfg.BLOSSOM_MEMORY_EMBEDDING_MODEL = "embed"
    cfg.BLOSSOM_MEMORY_EMBEDDING_API_URL = "https://models.example.test/embed"
    cfg.BLOSSOM_MEMORY_RERANKER_MODEL = "rerank"
    cfg.BLOSSOM_MEMORY_RERANKER_API_URL = "https://models.example.test/rerank"
    from src.services import blossom_memory

    made = []
    original = blossom_memory.OpenAICompatibleEmbedding.__init__
    marker = RuntimeError("reranker-construction-marker")

    def embedding(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)

    def reranker(*args, **kwargs):
        raise marker

    monkeypatch.setattr(blossom_memory.OpenAICompatibleEmbedding, "__init__", embedding)
    monkeypatch.setattr(blossom_memory, "OpenAICompatibleRerank", reranker)
    with pytest.raises(RuntimeError) as exc:
        await app.main()
    assert exc.value is marker
    assert len(made) == 1 and made[0]._client.is_closed


async def test_blossom_close_failure_still_closes_other_resources(setup_main):
    from types import SimpleNamespace

    from src.services.blossom_memory import BlossomMemoryManager

    closed = []

    async def embedding_close():
        closed.append("embedding")
        raise RuntimeError("embedding-close-marker")

    async def reranker_close():
        closed.append("reranker")

    manager = BlossomMemoryManager(
        setup_main, repository=SimpleNamespace(close=lambda: closed.append("repository")),
        embedding=SimpleNamespace(close=embedding_close),
        reranker=SimpleNamespace(close=reranker_close),
    )
    with pytest.raises(RuntimeError, match="embedding-close-marker"):
        await manager.close()
    assert closed == ["embedding", "reranker", "repository"]
