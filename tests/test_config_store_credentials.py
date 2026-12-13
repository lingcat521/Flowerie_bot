"""src/config_store/credentials.py 的单元测试（design.md §3 凭据引用）。

覆盖：CRUD、状态机流转（missing → configured → expired/revoked）、
backend 不可用时回落 FileVault、0600 权限（posix only）、
resolve 在 revoked/missing 时返回 None、list/status 输出无 secret、过期检测。

测试全部在 tmp 目录进行，不触真 keyring / 真网络（keyring 环境缺失时
用 sys.modules 桩模拟，属于 [FIXTURE] 级证据）。
"""
import json
import os
import stat
import sys
import time
from typing import Dict, List, Optional

import pytest

from src.config_store.credentials import (
    BackendUnavailableError,
    CredentialService,
    FileVaultBackend,
    KeyringSecretBackend,
)

_EXPIRED = time.time() - 3600
_FUTURE = time.time() + 3600


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "config_store.db")


@pytest.fixture()
def backend(tmp_path):
    return FileVaultBackend(str(tmp_path / "vault.json"))


@pytest.fixture()
def service(db_path, backend):
    svc = CredentialService(db_path, backend=backend)
    yield svc
    svc.close()


class _FakeKeyring:
    """keyring 模块的最小桩（[FIXTURE]）：set/get/delete_password + 异常语义。"""

    def __init__(self):
        self.store: Dict[str, Dict[str, str]] = {}

    def get_password(self, service, ref_id):
        return self.store.get(service, {}).get(ref_id)

    def set_password(self, service, ref_id, value):
        self.store.setdefault(service, {})[ref_id] = value

    def delete_password(self, service, ref_id):
        if ref_id not in self.store.get(service, {}):
            raise KeyError(ref_id)  # 模拟真实 keyring 对不存在条目抛错
        del self.store[service][ref_id]


class _RecordingBackend:
    """手写 SecretBackend 协议实现：记录调用，用于验证委托行为（[CODE]）。"""

    def __init__(self):
        self.puts: List[tuple] = []
        self.deletes: List[str] = []
        self.store: Dict[str, str] = {}

    @property
    def name(self) -> str:
        return "recording"

    def get(self, ref_id: str) -> Optional[str]:
        return self.store.get(ref_id)

    def put(self, ref_id: str, value: str) -> None:
        self.puts.append((ref_id, value))
        self.store[ref_id] = value

    def delete(self, ref_id: str) -> None:
        self.deletes.append(ref_id)
        self.store.pop(ref_id, None)


# ---------- 注册 / 状态机 ----------
def test_register_with_value_is_configured(service):
    ref = service.register("qq token", "onebot_token", "tok-123")
    assert ref.startswith("cref_")
    assert service.status(ref)["status"] == "configured"
    assert service.resolve(ref) == "tok-123"


def test_register_without_value_is_missing(service):
    ref = service.register("待填", "api_key")
    st = service.status(ref)
    assert st["status"] == "missing"
    assert st["label"] == "待填"
    assert st["kind"] == "api_key"
    # missing 状态下 resolve 拿不到值（先占位，之后再 rotate）
    assert service.resolve(ref) is None


def test_register_invalid_kind_raises(service):
    with pytest.raises(ValueError):
        service.register("x", "not_a_kind", "v")


def test_register_invalid_label_raises(service):
    with pytest.raises(ValueError):
        service.register("", "api_key", "v")


def test_missing_to_configured_via_rotate(service):
    ref = service.register("待填", "api_key")
    assert service.status(ref)["status"] == "missing"
    service.rotate(ref, "real-value")
    st = service.status(ref)
    assert st["status"] == "configured"
    assert st["rotated_at"] is not None
    assert service.resolve(ref) == "real-value"


def test_rotate_unknown_ref_raises(service):
    with pytest.raises(KeyError):
        service.rotate("cref_deadbeef", "v")


def test_rotate_rejects_empty_value(service):
    ref = service.register("x", "api_key", "v1")
    with pytest.raises(ValueError):
        service.rotate(ref, "")
    assert service.resolve(ref) == "v1"


def test_rotate_clears_expiry_and_revives_expired(service):
    ref = service.register("x", "oauth_refresh", "v1", expires_at=_EXPIRED)
    assert service.check_expiry() and service.status(ref)["status"] == "expired"
    service.rotate(ref, "v2")
    st = service.status(ref)
    assert st["status"] == "configured"
    # 轮换后旧的生命周期作废，expires_at 清空（不再立刻被重新标记过期）
    assert st["expires_at"] is None
    assert service.check_expiry() == []
    assert service.resolve(ref) == "v2"


def test_revoke_blocks_resolve(service):
    ref = service.register("x", "password", "p1")
    service.revoke(ref)
    st = service.status(ref)
    assert st["status"] == "revoked"
    assert service.resolve(ref) is None


# ---------- 删除 ----------
def test_delete_removes_row_and_secret(service, backend):
    ref = service.register("x", "api_key", "v1")
    assert backend.get(ref) == "v1"
    service.delete(ref)
    assert backend.get(ref) is None
    with pytest.raises(KeyError):
        service.status(ref)
    assert service.list() == []


def test_delete_is_idempotent(service):
    service.delete("cref_nope")  # 不存在不报错


def test_delete_unknown_row_keeps_backend_store_clean(db_path):
    # delete() 会无条件对 backend 做幂等删除（协议要求 delete 对不存在条目不报错），
    # 因此对未知 ref 调 delete 不应抛错、也不应残留任何明文。
    rec = _RecordingBackend()
    svc = CredentialService(db_path, backend=rec)
    try:
        svc.delete("cref_nope")
    finally:
        svc.close()
    assert rec.store == {}


# ---------- status / list 无 secret ----------
def test_status_and_list_never_contain_secret(service):
    secret = "s3cret-valu3"
    ref = service.register("prod", "onebot_token", secret, expires_at=_FUTURE,
                           metadata={"owner": "admin"})
    st = service.status(ref)
    assert set(st) == {"ref_id", "label", "kind", "backend", "status",
                       "expires_at", "created_at", "rotated_at", "metadata"}
    assert secret not in json.dumps(st, ensure_ascii=False)
    assert st["metadata"] == {"owner": "admin"}
    assert st["backend"] == "file_vault"

    listed = service.list()
    assert len(listed) == 1
    assert listed[0]["ref_id"] == ref
    assert secret not in json.dumps(listed, ensure_ascii=False)


def test_status_unknown_ref_raises(service):
    with pytest.raises(KeyError):
        service.status("cref_nope")


def test_list_sorted_by_created_at(db_path, backend):
    svc = CredentialService(db_path, backend=backend)
    try:
        refs = [svc.register(f"l{i}", "api_key", "v") for i in range(3)]
        assert [d["ref_id"] for d in svc.list()] == refs
    finally:
        svc.close()


# ---------- 过期检测 ----------
def test_check_expiry_marks_and_reports(service):
    expired = service.register("old", "oauth_refresh", "v", expires_at=_EXPIRED)
    fresh = service.register("new", "oauth_refresh", "v", expires_at=_FUTURE)
    no_expiry = service.register("plain", "api_key", "v")

    hit = service.check_expiry()
    assert [d["ref_id"] for d in hit] == [expired]
    assert service.status(expired)["status"] == "expired"
    assert service.status(fresh)["status"] == "configured"
    assert service.status(no_expiry)["status"] == "configured"


def test_check_expiry_is_idempotent(service):
    service.register("old", "api_key", "v", expires_at=_EXPIRED)
    assert len(service.check_expiry()) == 1
    assert service.check_expiry() == []  # 已是 expired，不再重复报告


def test_expired_ref_resolve_returns_none(service):
    ref = service.register("old", "api_key", "v", expires_at=_EXPIRED)
    service.check_expiry()
    assert service.status(ref)["status"] == "expired"
    assert service.resolve(ref) is None


# ---------- 默认 backend 回落 ----------
def test_default_backend_falls_back_to_filevault(db_path):
    # 本环境（Termux）无 keyring：默认后端应为 FileVaultBackend，
    # vault 路径为 db 同目录 vault.json（design.md §3 默认 data/vault.json 的同规则）。
    svc = CredentialService(db_path)
    try:
        assert isinstance(svc.backend, FileVaultBackend)
        assert svc.backend.vault_path == os.path.join(os.path.dirname(db_path), "vault.json")
        ref = svc.register("x", "api_key", "v")
        assert svc.resolve(ref) == "v"
    finally:
        svc.close()


def test_keyring_backend_unavailable_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)  # import keyring → ImportError
    with pytest.raises(BackendUnavailableError):
        KeyringSecretBackend()


def test_keyring_backend_roundtrip(monkeypatch):
    fake = _FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", fake)
    backend = KeyringSecretBackend()
    assert backend.name == "keyring"
    assert backend.get("cref_1") is None
    backend.put("cref_1", "tok")
    assert backend.get("cref_1") == "tok"
    backend.delete("cref_1")
    assert backend.get("cref_1") is None
    # delete 幂等：第二次不报错（即使底层对不存在条目抛异常）
    backend.delete("cref_1")


def test_default_backend_prefers_keyring(monkeypatch, db_path):
    monkeypatch.setitem(sys.modules, "keyring", _FakeKeyring())
    svc = CredentialService(db_path)
    try:
        assert isinstance(svc.backend, KeyringSecretBackend)
        ref = svc.register("x", "api_key", "v")
        assert svc.resolve(ref) == "v"
        assert svc.status(ref)["backend"] == "keyring"
    finally:
        svc.close()


def test_custom_backend_receives_calls(db_path):
    rec = _RecordingBackend()
    svc = CredentialService(db_path, backend=rec)
    try:
        ref = svc.register("x", "api_key", "v1")
        assert rec.puts == [(ref, "v1")]
        svc.rotate(ref, "v2")
        assert rec.puts[-1] == (ref, "v2")
        svc.revoke(ref)
        assert ref in rec.deletes
        svc.delete(ref)
        assert rec.deletes[-1] == ref
    finally:
        svc.close()


# ---------- FileVaultBackend ----------
def test_file_vault_put_creates_file(backend):
    assert not os.path.exists(backend.vault_path)
    backend.put("cref_1", "v")
    assert os.path.exists(backend.vault_path)
    assert backend.get("cref_1") == "v"


def test_file_vault_roundtrip_and_delete(backend):
    backend.put("cref_a", "1")
    backend.put("cref_b", "2")
    backend.put("cref_a", "1b")  # 覆盖
    assert backend.get("cref_a") == "1b"
    assert backend.get("cref_b") == "2"
    backend.delete("cref_a")
    assert backend.get("cref_a") is None
    assert backend.get("cref_b") == "2"
    backend.delete("cref_nope")  # 幂等


def test_file_vault_get_missing_file_returns_none(backend):
    assert backend.get("cref_1") is None


@pytest.mark.skipif(os.name != "posix", reason="0600 权限断言仅 posix 有意义")
def test_file_vault_0600_permissions(backend):
    backend.put("cref_1", "v")
    mode = stat.S_IMODE(os.stat(backend.vault_path).st_mode)
    assert mode == 0o600, f"期望 0600，实际 {oct(mode)}"
    # 再次写入后权限仍保持
    backend.put("cref_2", "v2")
    assert stat.S_IMODE(os.stat(backend.vault_path).st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="原子写残留检查仅 posix")
def test_file_vault_atomic_no_tmp_leftover(backend):
    backend.put("cref_1", "v")
    backend.put("cref_1", "v2")
    leftovers = [f for f in os.listdir(os.path.dirname(backend.vault_path) or ".")
                 if f.endswith(".tmp")]
    assert leftovers == []
    # 内容是最后一次完整写入
    with open(backend.vault_path, encoding="utf-8") as fh:
        assert json.load(fh) == {"cref_1": "v2"}


def test_two_services_share_db_and_vault(db_path, backend):
    # 与 store.py 分属不同连接的契约：CredentialService 各自独立开连接，
    # 两个实例对同一 db + 同一 backend 可见彼此写入。
    a = CredentialService(db_path, backend=backend)
    b = CredentialService(db_path, backend=backend)
    try:
        ref = a.register("x", "api_key", "v")
        assert b.resolve(ref) == "v"
        assert [d["ref_id"] for d in b.list()] == [ref]
    finally:
        a.close()
        b.close()
