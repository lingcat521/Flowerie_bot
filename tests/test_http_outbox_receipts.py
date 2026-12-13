"""HTTP receipt handling through the account sender and the persistent outbox."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import AccountRuntime, AccountScopeSender
from src.runtime.business_outbox import BusinessOutbox
from src.transport.transports import HTTPTransport
from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager


class HTTPOutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipts_survive_reopen_and_replay(self):
        cases = [
            (504, "gateway timed out", "unknown"),
            (408, "", "unknown"),
            (202, "", "unknown"),
            (201, '{"status":"ok","retcode":0,"data":{"message_id":"42"}}', "accepted"),
            (200, "[]", "unknown"),
            (403, "", "failed"),
            (200, '{"status":"failed","retcode":100}', "failed"),
        ]
        for status, body, expected in cases:
            with self.subTest(status=status, body=body), tempfile.TemporaryDirectory() as directory:
                poster = AsyncMock(return_value=(status, body))
                manager = UniversalConnectionManager()
                conn = UniversalConnection("acc", "http_webhook", "onebot11", {"url": "http://example.invalid"},
                                           AsyncMock(), poster=poster)
                await manager.register(conn)
                await manager.start_all()
                try:
                    self.assertTrue(await conn.wait_state("online"))
                    runtime = AccountRuntime("acc", "qq", sender=AccountScopeSender("acc", "onebot11", manager))
                    session = SessionKey("acc", "private", "12345")
                    path = str(Path(directory) / "business.db")
                    repo = BusinessRepository(path)
                    try:
                        result = await BusinessOutbox(repo).send(runtime, session, "hello", operation_key="op")
                        self.assertEqual(result.operation.status, expected)
                        if expected == "accepted":
                            self.assertEqual(result.operation.upstream_message_id, "42")
                        if body == "[]":
                            self.assertFalse(result.receipt.as_bool())
                    finally:
                        repo.close()
                    repo = BusinessRepository(path)
                    try:
                        outbox = BusinessOutbox(repo)
                        self.assertEqual([r.operation_key for r in outbox.list_pending("acc")],
                                         ["op"] if expected == "unknown" else [])
                        again = await outbox.send(runtime, session, "hello", operation_key="op")
                        self.assertTrue(again.duplicate)
                        poster.assert_awaited_once()
                    finally:
                        repo.close()
                finally:
                    await manager.stop_all()

    async def test_one_way_send_accepts_success_without_a_receipt(self):
        for status in (201, 202, 204, 403, 504):
            with self.subTest(status=status):
                transport = HTTPTransport("http://example.invalid", poster=AsyncMock(return_value=(status, "")))
                self.assertEqual(await transport.send({"event": "online"}, "report"), 200 <= status < 300)
