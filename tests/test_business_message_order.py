"""Equal timestamps must retain arrival order for history and the latest-message preview."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository


class MessageOrderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "business.db")
        self.session = SessionKey("account", "private", "123")
        repo = BusinessRepository(path)
        try:
            # IDs generated for these fixtures intentionally sort opposite to arrival.
            with patch("src.repositories.business_repository.new_message_id",
                       side_effect=["msg_f", "msg_a", "msg_b", "msg_c"]):
                for upstream, timestamp, is_new in [("first", 20, True), ("second", 20, True),
                                                    ("older", 10, True), ("first", 20, False)]:
                    recorded = repo.record_message(self.session, direction="inbound", source="fixture",
                                                   upstream_message_id=upstream, text=upstream, created_at=timestamp)
                    self.assertEqual(recorded, is_new)
        finally:
            repo.close()
        self.repo = BusinessRepository(path)
        self.addCleanup(self.repo.close)

    def test_history_preserves_tied_arrival_order(self):
        self.assertEqual([r.text for r in self.repo.list_messages(self.session)], ["older", "first", "second"])

    def test_limited_history_has_same_order(self):
        self.assertEqual([r.text for r in self.repo.list_messages(self.session, limit=2)], ["older", "first"])

    def test_preview_returns_last_arrival_among_latest_timestamp(self):
        self.assertEqual(self.repo.last_message(self.session).text, "second")
