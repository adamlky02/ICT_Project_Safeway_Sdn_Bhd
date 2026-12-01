"""History updates must use aware UTC values regardless of the host timezone."""

import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}), patch("dotenv.load_dotenv"):
    from backend.general import chat_history


class HistoryTimestampTests(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(id=uuid4(), title="Existing", updated_at=None)
        self.db = MagicMock()
        self.db.query.return_value.filter.return_value.first.return_value = self.session

    def assert_utc_update(self):
        self.assertIsNotNone(self.session.updated_at.tzinfo)
        self.assertEqual(self.session.updated_at.utcoffset(), timedelta(0))
        self.db.commit.assert_called_once()

    def test_saving_a_turn_writes_an_aware_utc_timestamp(self):
        chat_history.save_chat_turn(self.db, self.session.id, "Question", "Answer")
        self.assert_utc_update()

    def test_renaming_a_conversation_writes_an_aware_utc_timestamp(self):
        chat_history.update_session_title(self.db, str(self.session.id), str(uuid4()), "New title")
        self.assert_utc_update()


if __name__ == "__main__":
    unittest.main()
