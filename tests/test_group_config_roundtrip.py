import json
import os

import pytest

from src.config import Settings
from src.repositories.settings_repository import SettingsRepository
from src.services.config_service import ConfigService
from src.services.group_nicknames import GroupNicknameStore
from src.services.group_style_rules import GroupStyleRuleStore
from src.services.persona_manager import PersonaManager


def settings(path=None):
    return Settings(_env_file=path, DEEPSEEK_API_KEY="local-test", BOT_QQ=1)


@pytest.mark.parametrize(("key", "raw", "expected"), [
    ("SEARCH_BLOCKED_DOMAINS", "one.test,two.test", ["one.test", "two.test"]),
    ("SEARCH_SEARXNG_INSTANCES", "https://one.test/Case,https://two.test/API", ["https://one.test/Case", "https://two.test/API"]),
    ("MESSAGE_ANALYSIS_GROUP_IDS", "12,34", [12, 34]),
])
def test_legacy_csv_from_real_env_file(tmp_path, key, raw, expected):
    path = tmp_path / ".env"
    path.write_text(f"{key}={raw}\n")
    assert getattr(settings(path), key) == expected
    path.write_text(f"{key}={json.dumps(expected)}\n")
    assert getattr(settings(path), key) == expected


@pytest.mark.parametrize("lines", [["hello, world", "[字面]"], [], ['["一条"]']])
def test_saved_reply_lines_survive_restart(tmp_path, lines):
    path = tmp_path / ".env"
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    svc = ConfigService(settings(), repo, env_path=str(path))
    assert svc.update("POKE_REPLIES", "\n".join(lines))[0]
    assert svc.config.POKE_REPLIES == lines
    stamp = repo.get_config_meta("POKE_REPLIES")[1] + 2
    os.utime(path, (stamp, stamp))
    second = ConfigService(settings(path), repo, env_path=str(path))
    second.apply_persisted()
    assert second.config.POKE_REPLIES == lines
    assert next(c for c in second.list_configs() if c["key"] == "POKE_REPLIES")["current"] == "\n".join(lines)
    repo.close()


def test_bare_env_key_preserves_saved_setting(tmp_path):
    path = tmp_path / ".env"
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    repo.set_config("BOT_NICKNAME", "花")
    path.write_text("BOT_NICKNAME\n")
    stamp = repo.get_config_meta("BOT_NICKNAME")[1] + 2
    os.utime(path, (stamp, stamp))
    svc = ConfigService(settings(path), repo, env_path=str(path))
    svc.apply_persisted()
    assert svc.config.BOT_NICKNAME == repo.get_config("BOT_NICKNAME") == "花"
    repo.close()


@pytest.mark.parametrize("store_type", [GroupNicknameStore, GroupStyleRuleStore])
def test_prefixed_group_json_survives_later_edit(tmp_path, store_type):
    path = str(tmp_path / "groups.json")
    with open(path, "w", encoding="utf-8-sig") as handle:
        json.dump({"1": "旧值"}, handle)
    s = store_type(path)
    s.set(2, "新值")
    assert store_type(path).get(1) == "旧值"


@pytest.mark.parametrize("store_type", [GroupNicknameStore, GroupStyleRuleStore])
def test_failed_group_edit_is_not_committed_later(tmp_path, monkeypatch, store_type):
    path = str(tmp_path / "groups.json")
    store = store_type(path)
    store.set(1, "已保存")
    def fail(*args):
        raise OSError("replace failed")
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError):
            store.delete(1)
    assert store.get(1) == "已保存"
    store.set(2, "另一个群")
    assert store_type(path).get(1) == "已保存"


def test_nickname_reset_returns_effective_group_name(tmp_path):
    store = GroupNicknameStore(str(tmp_path / "n.json"))
    store.set_group(1, "群昵称")
    store.set(1, "atri", "人设昵称")
    assert store.set(1, "atri", "") == store.get(1, "atri") == "群昵称"


def test_legacy_nickname_bad_key_does_not_break_group_list(tmp_path):
    path = tmp_path / "n.json"
    path.write_text('{"1":"群昵称","legacy":"旧字段","²":"无法解析"}')
    store = GroupNicknameStore(str(path))
    assert store.list_groups() == [1]


def test_clear_persona_description(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    mgr = PersonaManager(repo)
    assert mgr.create_persona("demo", "测试", description="介绍", system_prompt="测试提示")[0]
    assert mgr.update_persona("demo", description="")[0]
    assert mgr.get_persona("demo")["description"] == ""
    repo.close()


def test_retry_legacy_pending_integer_array(tmp_path):
    path = tmp_path / ".env"
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    repo.set_configs({"ALLOWED_GROUP_IDS": "[10,20]"}, sync_env=True)
    svc = ConfigService(settings(), repo, env_path=str(path))
    assert svc.apply_persisted() == 1
    assert not repo.pending_env_config_keys()
    assert settings(path).ALLOWED_GROUP_IDS == [10, 20]
    repo.close()


def test_legacy_persisted_boolean_whitespace(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    repo.set_config("MCP_ENABLED", " TRUE ")
    svc = ConfigService(settings(), repo)
    svc.apply_persisted()
    assert svc.config.MCP_ENABLED is True
    repo.close()


def test_manual_env_reply_array_preserves_item_boundaries(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    repo.set_config("POKE_REPLIES", "旧")
    path = tmp_path / ".env"
    svc = ConfigService(settings(), repo, env_path=str(path))
    replies = ["第一行\n第二行", "", "下一条"]
    svc.env_store.update({"POKE_REPLIES": json.dumps(replies)})
    stamp = repo.get_config_meta("POKE_REPLIES")[1] + 2
    os.utime(path, (stamp, stamp))
    svc.apply_persisted()
    assert svc.config.POKE_REPLIES == replies
    path.unlink()
    restarted = ConfigService(settings(), repo, env_path=str(path))
    restarted.apply_persisted()
    assert restarted.config.POKE_REPLIES == replies
    repo.close()


def test_manual_instance_csv_replaces_saved_list_on_restart(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    repo.set_config("SEARCH_SEARXNG_INSTANCES", "https://old.test")
    path = tmp_path / ".env"
    path.write_text("SEARCH_SEARXNG_INSTANCES=https://one.test/A,https://two.test/B\n")
    stamp = repo.get_config_meta("SEARCH_SEARXNG_INSTANCES")[1] + 2
    os.utime(path, (stamp, stamp))
    svc = ConfigService(settings(path), repo, env_path=str(path))
    svc.apply_persisted()
    assert svc.config.SEARCH_SEARXNG_INSTANCES == ["https://one.test/A", "https://two.test/B"]
    repo.close()


def test_recover_reply_list_previously_imported_as_one_string(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    path = tmp_path / ".env"
    encoded = json.dumps(["旧回复", "另一条"], ensure_ascii=False)
    svc = ConfigService(settings(), repo, env_path=str(path))
    svc.env_store.update({"POKE_REPLIES": encoded})
    repo.set_config("POKE_REPLIES", encoded)
    stamp = repo.get_config_meta("POKE_REPLIES")[1] - 10
    os.utime(path, (stamp, stamp))
    svc.apply_persisted()
    assert svc.config.POKE_REPLIES == ["旧回复", "另一条"]
    path.unlink()
    restarted = ConfigService(settings(), repo, env_path=str(path))
    restarted.apply_persisted()
    assert restarted.config.POKE_REPLIES == svc.config.POKE_REPLIES
    repo.close()
