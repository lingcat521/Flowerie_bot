"""跨平台媒体共享单测。

覆盖：
1. 注册：内容哈希、空内容拒绝、重复注册幂等；
2. 共享：引用落库、按房间查询带出处；
3. 隐私：私密素材只能进同账号私聊，拒绝原因稳定；
4. 撤销；按哈希反查。
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from src.business.media_share import MediaLibrary, digest_of


class _Store:
    """最小 Store 替身：只实现 transaction()，与真实 Store 的调用面一致。"""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")

    def transaction(self, *, write=True):
        @contextlib.contextmanager
        def ctx():
            with self.db:
                if write:
                    self.db.execute("BEGIN IMMEDIATE")
                yield self.db.execute

        return ctx()

    def close(self):
        self.db.close()

@pytest.fixture
def lib(tmp_path):
    store = _Store(str(tmp_path / "w.db"))
    yield MediaLibrary(store, clock=lambda: 1000.0)
    store.close()


def test_register_computes_digest(lib):
    media = lib.register(b"hello", kind="image", origin_platform="qq",
                         origin_account="acc", origin_room="room")
    assert media.digest == digest_of(b"hello")
    assert lib.get(media.aid).digest == media.digest


def test_empty_media_rejected(lib):
    with pytest.raises(ValueError):
        lib.register(b"", kind="image", origin_platform="qq",
                     origin_account="acc", origin_room="room")


def test_register_is_idempotent(lib):
    a = lib.register(b"x", kind="image", origin_platform="qq", origin_account="a", origin_room="r")
    b = lib.register(b"x", kind="image", origin_platform="qq", origin_account="a", origin_room="r")
    assert a.aid == b.aid


def test_share_creates_reference_and_lists_with_origin(lib):
    media = lib.register(b"x", kind="image", origin_platform="qq",
                         origin_account="a", origin_room="r", name="图")
    assert lib.share(media.aid, platform="feishu", account="b", room="room1",
                     private_room=False).ok
    rows = lib.shared_with("feishu", "b", "room1")
    assert rows[0]["aid"] == media.aid
    assert rows[0]["origin_platform"] == "qq"


def test_share_unknown_asset_refused(lib):
    result = lib.share("nope", platform="x", account="a", room="r", private_room=True)
    assert result.refused and result.reason == "unknown_asset"


def test_private_asset_requires_private_room(lib):
    media = lib.register(b"secret", kind="image", origin_platform="qq",
                         origin_account="a", origin_room="r", private=True)
    assert lib.share(media.aid, platform="qq", account="a", room="g",
                     private_room=False).reason == "private_asset_needs_private_room"
    assert lib.share(media.aid, platform="qq", account="a", room="p",
                     private_room=True).ok


def test_private_asset_cannot_cross_account(lib):
    media = lib.register(b"secret", kind="image", origin_platform="qq",
                         origin_account="a", origin_room="r", private=True)
    assert lib.share(media.aid, platform="qq", account="b", room="p",
                     private_room=True).reason == "private_asset_cross_account"


def test_revoke_removes_reference(lib):
    media = lib.register(b"x", kind="file", origin_platform="qq",
                         origin_account="a", origin_room="r")
    lib.share(media.aid, platform="qq", account="a", room="r", private_room=True)
    assert lib.revoke(media.aid, platform="qq", account="a", room="r")
    assert lib.shared_with("qq", "a", "r") == []


def test_find_by_digest(lib):
    media = lib.register(b"x", kind="file", origin_platform="qq",
                         origin_account="a", origin_room="r")
    assert lib.find_by_digest(media.digest)[0]["aid"] == media.aid
