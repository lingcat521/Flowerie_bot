"""Configuration save atomicity, interrupted .env synchronization and API results."""

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.config import Settings
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.web_ui import WebUIServer


@pytest.fixture
def service(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-transaction-key")
    svc = ConfigService(config, repo, env_path=str(tmp_path / ".env"))
    svc.env_store.update({"MAX_REPLY_LENGTH": "40", "BOT_COOLDOWN": "2", "USER_COOLDOWN": "5"})
    try:
        yield svc
    finally:
        repo.close()


@pytest.mark.parametrize("failure_table", ["app_config", "app_config_env_pending"])
def test_failed_second_row_rolls_back_entire_batch(service, tmp_path, failure_table):
    repo = service.repository
    repo.set_configs({"MAX_REPLY_LENGTH": "40", "BOT_COOLDOWN": "2"})
    before = (tmp_path / ".env").read_bytes()
    repo._conn.execute(f"""
        CREATE TRIGGER reject_cooldown BEFORE INSERT ON {failure_table}
        WHEN NEW.key = 'BOT_COOLDOWN'
        BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END
    """)
    ok, _ = service.update_many({"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"})
    assert not ok
    assert repo.get_config("MAX_REPLY_LENGTH") == "40"
    assert repo.get_config("BOT_COOLDOWN") == "2"
    assert (service.config.MAX_REPLY_LENGTH, service.config.BOT_COOLDOWN) == (40, 2)
    assert (tmp_path / ".env").read_bytes() == before
    assert not repo.pending_env_config_keys()

    repo._conn.execute("DROP TRIGGER reject_cooldown")
    assert service.update_many({"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"})[0]
    assert repo.get_config("MAX_REPLY_LENGTH") == "65"


def test_env_failure_is_durable_and_restart_recovers_pending_keys(service, tmp_path, monkeypatch):
    repo = service.repository
    repo.set_config("USER_COOLDOWN", "5")
    original = service.env_store.update

    def fail_file(values):
        assert values == {"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"}
        assert service.config.MAX_REPLY_LENGTH == 65
        assert repo.get_config("MAX_REPLY_LENGTH") == "65"
        raise OSError("disk unavailable")

    monkeypatch.setattr(service.env_store, "update", fail_file)
    ok, message = service.update_many({"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"})
    assert ok and ".env 待同步" in message
    assert repo.pending_env_config_keys() == {"MAX_REPLY_LENGTH", "BOT_COOLDOWN"}
    assert service.get_value("MAX_REPLY_LENGTH") == "65"
    assert service.env_store.read_values()["MAX_REPLY_LENGTH"] == "40"
    # An unrelated manual edit should still be imported while the failed batch is repaired.
    original({"USER_COOLDOWN": "7"})
    timestamp = time.time() + 1
    os.utime(tmp_path / ".env", (timestamp, timestamp))
    restarted = Settings(_env_file=tmp_path / ".env", BOT_QQ=10001, DEEPSEEK_API_KEY="test-transaction-key")
    second_repo = SettingsRepository(str(tmp_path / "settings.db"))
    try:
        svc = ConfigService(restarted, second_repo, env_path=str(tmp_path / ".env"))
        assert svc.apply_persisted() == 3
        assert (restarted.MAX_REPLY_LENGTH, restarted.BOT_COOLDOWN, restarted.USER_COOLDOWN) == (65, 3, 7)
        assert svc.env_store.read_values() == {
            "MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3", "USER_COOLDOWN": "7",
        }
        assert not second_repo.pending_env_config_keys()
    finally:
        second_repo.close()


@pytest.mark.parametrize("crash_at", ["publish", "file_written"])
def test_interrupted_save_replays_on_restart(service, tmp_path, monkeypatch, crash_at):
    original = service.env_store.update

    def crash(values):
        if crash_at == "file_written":
            original(values)
        raise SystemExit("simulated process termination")

    if crash_at == "publish":
        monkeypatch.setattr(service, "_publish", crash)
    else:
        monkeypatch.setattr(service.env_store, "update", crash)
    with pytest.raises(SystemExit):
        service.update_many({"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"})
    assert service.repository.get_config("MAX_REPLY_LENGTH") == "65"
    assert service.repository.pending_env_config_keys() == {"MAX_REPLY_LENGTH", "BOT_COOLDOWN"}
    second_repo = SettingsRepository(str(tmp_path / "settings.db"))
    try:
        config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-transaction-key")
        recovered = ConfigService(config, second_repo, env_path=str(tmp_path / ".env"))
        recovered.apply_persisted()
        assert (config.MAX_REPLY_LENGTH, config.BOT_COOLDOWN) == (65, 3)
        assert recovered.env_store.read_values()["MAX_REPLY_LENGTH"] == "65"
        assert not second_repo.pending_env_config_keys()
    finally:
        second_repo.close()


def test_next_save_retries_pending_keys_with_latest_values(service, monkeypatch):
    original = service.env_store.update

    def unavailable(values):
        raise OSError("unavailable")

    monkeypatch.setattr(service.env_store, "update", unavailable)
    assert service.update("MAX_REPLY_LENGTH", "65")[0]
    monkeypatch.setattr(service.env_store, "update", original)
    assert service.update_many({"MAX_REPLY_LENGTH": "70", "BOT_COOLDOWN": "3"})[0]
    assert service.env_store.read_values()["MAX_REPLY_LENGTH"] == "70"
    assert not service.repository.pending_env_config_keys()


def test_failed_sync_ack_keeps_pending_record_for_retry(service):
    repo = service.repository
    repo._conn.execute("""
        CREATE TRIGGER reject_ack BEFORE UPDATE ON app_config
        WHEN NEW.key = 'MAX_REPLY_LENGTH'
        BEGIN SELECT RAISE(ABORT, 'simulated acknowledgement failure'); END
    """)
    ok, message = service.update("MAX_REPLY_LENGTH", "65")
    assert ok and ".env 待同步" in message
    assert service.env_store.read_values()["MAX_REPLY_LENGTH"] == "65"
    assert repo.get_config("MAX_REPLY_LENGTH") == "65"
    assert repo.pending_env_config_keys() == {"MAX_REPLY_LENGTH"}
    repo._conn.execute("DROP TRIGGER reject_ack")
    assert service.update("BOT_COOLDOWN", "3")[0]
    assert not repo.pending_env_config_keys()


def test_concurrent_batches_publish_matching_database_memory_and_file(service):
    def save(index):
        return service.update_many({"MAX_REPLY_LENGTH": str(60 + index), "BOT_COOLDOWN": str(index)})

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(save, range(12)))
    assert all(ok for ok, _ in outcomes)
    db = dict(service.repository.list_configs())
    env = service.env_store.read_values()
    assert int(db["MAX_REPLY_LENGTH"]) - 60 == int(db["BOT_COOLDOWN"])
    assert db == {key: env[key] for key in db}
    assert service.config.MAX_REPLY_LENGTH == int(db["MAX_REPLY_LENGTH"])
    assert service.config.BOT_COOLDOWN == int(db["BOT_COOLDOWN"])
    assert not service.repository.pending_env_config_keys()


def test_existing_database_can_open_and_batch_save(tmp_path):
    path = str(tmp_path / "old-settings.db")
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE app_config (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)")
        old.execute("INSERT INTO app_config VALUES ('MAX_REPLY_LENGTH', '45', 1)")
    repo = SettingsRepository(path)
    try:
        assert repo.get_config("MAX_REPLY_LENGTH") == "45"
        repo.set_configs({"MAX_REPLY_LENGTH": "65", "BOT_COOLDOWN": "3"}, sync_env=True)
        assert repo.pending_env_config_keys() == {"MAX_REPLY_LENGTH", "BOT_COOLDOWN"}
        assert repo.delete_config("BOT_COOLDOWN")
        assert repo.pending_env_config_keys() == {"MAX_REPLY_LENGTH"}
    finally:
        repo.close()


async def test_analysis_http_warns_about_file_failure_and_clears_secret(service, tmp_path, monkeypatch):
    secret = "sensitive-test-analysis-key"
    key = "MESSAGE_ANALYSIS_PREFERENCE_API_KEY"
    service.config.MESSAGE_ANALYSIS_PREFERENCE_API_KEY = secret

    def fail(values):
        raise OSError("file write error")

    monkeypatch.setattr(service.env_store, "update", fail)
    server = WebUIServer(service.config, service, data_dir=str(tmp_path / "webui"))
    async with TestClient(TestServer(server.build_app())) as client:
        auth = {"Authorization": "Bearer " + server._issue_token()}
        response = await client.patch("/api/config/message-analysis", headers=auth, json={
            key: None, "MESSAGE_ANALYSIS_PREFERENCE_MODEL": "updated-model",
        })
        result = await response.json()
        assert response.status == 200 and result["ok"]
        assert ".env 待同步" in result["warning"]
        assert secret not in await response.text()
        assert service.config.MESSAGE_ANALYSIS_PREFERENCE_API_KEY == ""
        assert service.repository.get_config(key) == ""
        state = await (await client.get("/api/config/message-analysis", headers=auth)).json()
        assert not state["secrets_configured"][key] and key not in state["values"]
    config = Settings(_env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="test-transaction-key")
    recovered = ConfigService(config, service.repository, env_path=str(tmp_path / ".env"))
    recovered.apply_persisted()
    assert recovered.env_store.read_values()[key] == ""
    assert config.MESSAGE_ANALYSIS_PREFERENCE_MODEL == "updated-model"


async def test_analysis_http_reports_database_failure_without_partial_save(service, tmp_path):
    service.repository._conn.execute("""
        CREATE TRIGGER reject_model BEFORE INSERT ON app_config
        WHEN NEW.key = 'MESSAGE_ANALYSIS_TOXIC_MODEL'
        BEGIN SELECT RAISE(ABORT, 'simulated database failure'); END
    """)
    before = (tmp_path / ".env").read_bytes()
    server = WebUIServer(service.config, service, data_dir=str(tmp_path / "webui"))
    async with TestClient(TestServer(server.build_app())) as client:
        response = await client.patch(
            "/api/config/message-analysis",
            headers={"Authorization": "Bearer " + server._issue_token()},
            json={"MESSAGE_ANALYSIS_PREFERENCE_MODEL": "new-preference",
                  "MESSAGE_ANALYSIS_TOXIC_MODEL": "new-toxic"},
        )
        assert response.status == 500
        assert (await response.json())["code"] == "write_failed"
    assert service.config.MESSAGE_ANALYSIS_PREFERENCE_MODEL == ""
    assert service.repository.get_config("MESSAGE_ANALYSIS_PREFERENCE_MODEL") is None
    assert not service.repository.pending_env_config_keys()
    assert (tmp_path / ".env").read_bytes() == before
