"""身份存储单测：身份模型 + 会话键 + 账号仓库（不触真机/真网络）。

覆盖（[FIXTURE] 全部为本地构造数据）：
- 账号 CRUD（upsert/get/list/按业务键取/状态流转）
- ID 生成格式与唯一性（200 个不重复）
- external_id 校验（合法/非法用例）
- 绑定写入 + 按 self_identity 反查 + list_bindings
- unclaimed 账号状态流转（迁移占位 → 启用）
- SessionKey composite/from_composite round-trip + 非法 conversation_type 拒绝
"""
import time

import pytest

from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    as_int,
    new_account_id,
    new_binding_id,
    new_connection_id,
    validate_external_id,
)
from src.identity.session import SessionKey
from src.repositories.account_repository import AccountRepository


@pytest.fixture()
def repo(tmp_path):
    store = AccountRepository(str(tmp_path / "identity.db"))
    yield store
    store.close()


def _make_account(account_id=None, platform_id="qq", display_name="默认 QQ",
                  status="active", note=""):
    return AccountRecord(
        account_id=account_id or new_account_id(),
        platform_id=platform_id,
        display_name=display_name,
        account_type="",
        status=status,
        note=note,
        created_at=time.time(),
        updated_at=time.time(),
    )


# ---------- ID 生成 ----------
@pytest.mark.parametrize("gen,prefix", [
    (new_account_id, "acc_"),
    (new_connection_id, "conn_"),
    (new_binding_id, "bind_"),
])
def test_id_format_and_uniqueness(gen, prefix):
    ids = {gen() for _ in range(200)}
    assert len(ids) == 200, "200 次生成必须互不重复"
    for value in ids:
        assert value.startswith(prefix)
        assert len(value) == len(prefix) + 8
        assert all(c in "0123456789abcdef" for c in value[len(prefix):])
        int(value[len(prefix):], 16)  # 合法 hex


# ---------- external_id 校验 ----------
@pytest.mark.parametrize("value", [
    "12345", "00123", "0", "a" * 128, "user_abc-12@x:y+z", "wechat_official",
])
def test_validate_external_id_valid(value):
    assert validate_external_id(value) is True


@pytest.mark.parametrize("value", [
    "", " ", "a" * 129, "has space", "中文", "quote\"x", "semi;x", "new\nline",
    None, 12345, ["123"], {"id": "1"},
])
def test_validate_external_id_invalid(value):
    assert validate_external_id(value) is False


@pytest.mark.parametrize("value,expected", [
    ("12345", 12345),
    ("00123", 123),  # 兼容视图只关心数值语义，存储仍保留原字符串
    (12345, 12345),
    ("abc", None),
    ("12.5", None),
    (None, None),
    (True, None),  # bool 不当数字用
    ([], None),
])
def test_as_int(value, expected):
    assert as_int(value) == expected


# ---------- 账号 CRUD ----------
def test_account_upsert_get_roundtrip(repo):
    account = _make_account(display_name="工作微信", platform_id="wechat", note="备注")
    repo.upsert(account)
    fetched = repo.get(account.account_id)
    assert fetched == account


def test_account_upsert_preserves_created_at_and_updates_updated_at(repo):
    account = _make_account()
    repo.upsert(account)
    before = repo.get(account.account_id)
    time.sleep(0.01)
    updated = AccountRecord(
        account_id=account.account_id, platform_id=account.platform_id,
        display_name="改名", account_type=account.account_type, status="active",
        note=account.note, created_at=account.created_at, updated_at=time.time(),
    )
    repo.upsert(updated)
    after = repo.get(account.account_id)
    assert after.display_name == "改名"
    assert after.created_at == before.created_at  # created_at 不被覆盖
    assert after.updated_at > before.updated_at


def test_account_get_missing_returns_none(repo):
    assert repo.get("acc_does_not_exist") is None


def test_account_list_filters_by_platform(repo):
    qq = _make_account(platform_id="qq", display_name="默认 QQ")
    wx = _make_account(platform_id="wechat", display_name="工作微信")
    repo.upsert(qq)
    repo.upsert(wx)
    assert {a.account_id for a in repo.list()} == {qq.account_id, wx.account_id}
    assert {a.account_id for a in repo.list("qq")} == {qq.account_id}
    assert repo.list("instagram") == []


def test_get_account_by_platform_and_display(repo):
    account = _make_account(platform_id="qq", display_name="默认 QQ")
    repo.upsert(account)
    found = repo.get_account_by_platform_and_display("qq", "默认 QQ")
    assert found is not None and found.account_id == account.account_id
    assert repo.get_account_by_platform_and_display("qq", "不存在") is None


def test_unclaimed_status_flow(repo):
    """迁移占位账号：unclaimed → active（人工绑定后启用）。[FIXTURE]"""
    account = _make_account(status="unclaimed", note="迁移中无法确定归属")
    repo.upsert(account)
    assert repo.get(account.account_id).status == "unclaimed"

    assert repo.update_status(account.account_id, "active") is True
    assert repo.get(account.account_id).status == "active"

    assert repo.update_status(account.account_id, "disabled") is True
    assert repo.get(account.account_id).status == "disabled"

    assert repo.update_status("acc_missing", "active") is False


# ---------- 软件 ----------
def test_platform_upsert_and_list(repo):
    repo.upsert_platform(PlatformRecord(platform_id="qq", display_name="QQ", icon="🐧",
                                        kind="onebot", built_in=True))
    repo.upsert_platform(PlatformRecord(platform_id="wechat", display_name="微信", built_in=True))
    repo.upsert_platform(PlatformRecord(platform_id="mycorp", display_name="企业自建",
                                        kind="custom", built_in=False))
    all_platforms = repo.list_platforms()
    assert {p.platform_id for p in all_platforms} == {"qq", "wechat", "mycorp"}

    built_in = repo.list_platforms(built_in_only=True)
    assert {p.platform_id for p in built_in} == {"qq", "wechat"}
    custom = repo.list_platforms(built_in_only=False)
    assert {p.platform_id for p in custom} == {"mycorp"}

    # upsert 覆盖展示信息，platform_id 不变
    repo.upsert_platform(PlatformRecord(platform_id="qq", display_name="QQ 频道", icon="💬",
                                        kind="onebot", built_in=True))
    refreshed = next(p for p in repo.list_platforms() if p.platform_id == "qq")
    assert refreshed.display_name == "QQ 频道" and refreshed.icon == "💬"


# ---------- 连接 ----------
def test_connection_upsert_get_roundtrip(repo):
    conn = ConnectionRecord(
        connection_id=new_connection_id(), transport="forward_ws", protocol="onebot11",
        impl_hint="napcat", label="公司正向 WS", status="offline",
        created_at=time.time(), updated_at=time.time(),
    )
    repo.upsert_connection(conn)
    assert repo.get_connection(conn.connection_id) == conn
    assert repo.get_connection("conn_missing") is None

    online = ConnectionRecord(
        connection_id=conn.connection_id, transport=conn.transport, protocol=conn.protocol,
        impl_hint=conn.impl_hint, label=conn.label, status="online",
        created_at=conn.created_at, updated_at=time.time(),
    )
    repo.upsert_connection(online)
    assert repo.get_connection(conn.connection_id).status == "online"


# ---------- 绑定 ----------
def _make_binding(account_id, connection_id, self_identity=None, role="both"):
    return AccountBinding(
        binding_id=new_binding_id(),
        account_id=account_id,
        connection_id=connection_id,
        role=role,
        self_identity=self_identity if self_identity is not None else {},
    )


def test_binding_upsert_get_and_list(repo):
    account = _make_account()
    conn = ConnectionRecord(connection_id=new_connection_id(), transport="forward_ws",
                            protocol="onebot12", created_at=time.time(), updated_at=time.time())
    repo.upsert(account)
    repo.upsert_connection(conn)

    binding = _make_binding(account.account_id, conn.connection_id,
                            {"platform": "qq", "user_id": "12345"})
    repo.upsert_binding(binding)
    fetched = repo.get_binding(binding.binding_id)
    assert fetched == binding
    assert repo.get_binding("bind_missing") is None
    assert [b.binding_id for b in repo.list_bindings(account.account_id)] == [binding.binding_id]
    assert repo.list_bindings("acc_missing") == []


def test_get_binding_by_self(repo):
    account = _make_account(platform_id="qq", display_name="默认 QQ")
    conn = ConnectionRecord(connection_id=new_connection_id(), transport="forward_ws",
                            protocol="onebot12", created_at=time.time(), updated_at=time.time())
    repo.upsert(account)
    repo.upsert_connection(conn)

    # 一个端点承载多账号：按事件里的 self 显式映射 [FIXTURE]
    b1 = _make_binding(account.account_id, conn.connection_id,
                       {"platform": "qq", "user_id": "10086"})
    b2 = _make_binding(account.account_id, conn.connection_id,
                       {"platform": "qq", "user_id": "10010"})
    repo.upsert_binding(b1)
    repo.upsert_binding(b2)

    found = repo.get_binding_by_self("qq", "10086")
    assert found is not None
    assert found.binding_id == b1.binding_id
    assert found.self_identity == {"platform": "qq", "user_id": "10086"}

    # user_id 比较对数字与字符串兼容（外部 ID 为不透明字符串，网关可能上报数字）
    assert repo.get_binding_by_self("qq", 10010).binding_id == b2.binding_id

    assert repo.get_binding_by_self("wechat", "10086") is None
    assert repo.get_binding_by_self("qq", "unknown") is None
    assert repo.get_binding_by_self("", "10086") is None
    assert repo.get_binding_by_self("qq", "") is None


def test_get_binding_by_self_tolerates_broken_json(repo):
    """坏行（JSON 损坏）应被跳过而非抛异常。[FIXTURE]"""
    account = _make_account()
    repo.upsert(account)
    with repo._lock:
        repo._conn.execute(
            "INSERT INTO bindings (binding_id, account_id, connection_id, role, self_identity)"
            " VALUES ('bind_bad', ?, 'conn_x', 'both', 'not-a-json')"
            " ON CONFLICT(binding_id) DO UPDATE SET self_identity='not-a-json'",
            (account.account_id,),
        )
        repo._conn.commit()
    assert repo.get_binding("bind_bad").self_identity == {}
    assert repo.get_binding_by_self("qq", "10086") is None


def test_binding_self_identity_roundtrip_keeps_opaque_ids(repo):
    """前导零/超长数字等不透明 ID 必须原样存取。[FIXTURE]"""
    account = _make_account()
    repo.upsert(account)
    identity = {"platform": "telegram", "user_id": "000123", "extra_id": "9" * 40}
    binding = _make_binding(account.account_id, "conn_x", identity)
    repo.upsert_binding(binding)
    fetched = repo.get_binding(binding.binding_id)
    assert fetched.self_identity == identity


# ---------- SessionKey ----------
def test_session_key_composite_roundtrip():
    key = SessionKey(account_id="acc_abcd1234", conversation_type="group",
                     external_id="987654321", scope_extra="")
    assert key.composite() == "acc_abcd1234|group|987654321|"
    assert SessionKey.from_composite(key.composite()) == key


def test_session_key_composite_with_scope_extra():
    key = SessionKey(account_id="acc_1", conversation_type="channel",
                     external_id="C0123", scope_extra="tenant_a/topic_x")
    assert key.composite() == "acc_1|channel|C0123|tenant_a/topic_x"
    assert SessionKey.from_composite(key.composite()) == key


def test_session_key_scope_extra_with_pipe_preserved():
    """scope_extra 含 "|" 时 from_composite 必须完整保留（maxsplit=3）。[CODE]"""
    key = SessionKey(account_id="acc_1", conversation_type="private",
                     external_id="u_1", scope_extra="a|b|c")
    assert SessionKey.from_composite(key.composite()) == key


def test_session_key_composite_uniqueness_across_conversations():
    base = {"account_id": "acc_1", "external_id": "123"}
    keys = {
        SessionKey(conversation_type=t, **base).composite()
        for t in ("group", "private", "channel", "temp")
    }
    assert len(keys) == 4


@pytest.mark.parametrize("conversation_type", ["", "GROUP", "guild", "public", "direct", None])
def test_session_key_rejects_invalid_conversation_type(conversation_type):
    with pytest.raises(ValueError):
        SessionKey(account_id="acc_1", conversation_type=conversation_type, external_id="123")


def test_session_key_from_composite_rejects_malformed():
    with pytest.raises(ValueError):
        SessionKey.from_composite("acc_1|group")  # 段数不足
    with pytest.raises(ValueError):
        SessionKey.from_composite("acc_1|GROUP|123|")  # 合法段数但非法类型


def test_session_key_frozen():
    import dataclasses

    key = SessionKey(account_id="acc_1", conversation_type="group", external_id="123")
    with pytest.raises(dataclasses.FrozenInstanceError):
        key.conversation_type = "private"


# ---------- 删除接口（公开 API，供迁移回滚/卸载流使用） ----------
def _make_connection(connection_id=None, transport="forward_ws", protocol="onebot11"):
    return ConnectionRecord(
        connection_id=connection_id or new_connection_id(), transport=transport,
        protocol=protocol, impl_hint="", label="", status="offline",
        created_at=time.time(), updated_at=time.time(),
    )


def _delete_setup(repo):
    repo.upsert_platform(PlatformRecord(platform_id="qq", display_name="QQ"))
    account = _make_account()
    repo.upsert(account)
    conn = _make_connection()
    repo.upsert_connection(conn)
    repo.upsert_binding(_make_binding(account.account_id, conn.connection_id,
                                       self_identity={"platform": "qq", "user_id": "7"}))
    return account, conn


def test_delete_binding_idempotent(repo):
    account, conn = _delete_setup(repo)
    binding = repo.list_bindings(account.account_id)[0]
    assert repo.delete_binding(binding.binding_id) is True
    assert repo.delete_binding(binding.binding_id) is False  # 不存在返回 False，幂等
    assert repo.get_binding(binding.binding_id) is None


def test_delete_connection_cascades_bindings(repo):
    account, conn = _delete_setup(repo)
    binding = repo.list_bindings(account.account_id)[0]
    assert repo.delete_connection(conn.connection_id) is True
    assert repo.get_connection(conn.connection_id) is None
    assert repo.get_binding(binding.binding_id) is None      # 级联删绑定，无孤儿
    assert repo.get(account.account_id) is not None          # 账号不随连接删


def test_delete_connection_without_cascade_keeps_binding(repo):
    account, conn = _delete_setup(repo)
    binding = repo.list_bindings(account.account_id)[0]
    assert repo.delete_connection(conn.connection_id, cascade_bindings=False) is True
    assert repo.get_binding(binding.binding_id) is not None  # 显式保留


def test_delete_account_cascades_bindings(repo):
    account, conn = _delete_setup(repo)
    binding = repo.list_bindings(account.account_id)[0]
    assert repo.delete_account(account.account_id) is True
    assert repo.get(account.account_id) is None
    assert repo.get_binding(binding.binding_id) is None      # 级联删绑定
    assert repo.get_connection(conn.connection_id) is not None   # 连接不随账号删
    assert repo.list_platforms()                              # 内置软件不随账号删
