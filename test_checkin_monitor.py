from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import app


class CheckinMonitor(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = patch.object(app, "DB", Path(folder.name) / "event.db")
        db.start()
        self.addCleanup(db.stop)
        app.init_database()
        app.insert_participants([("첫참가자", "01098761234", "기타", True),
                                 ("동반자", "01000005678", "복지관 이용인", True)])

    def feed(self):
        handler = Mock()
        app.App.show_checkins(handler)
        return handler.render.call_args.args[1]

    def test_duplicate_and_reversal(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: app.record_on_site("arrive", 1), range(2)))
        self.assertCountEqual(results, [True, False])
        self.assertTrue(app.record_on_site("cancel-arrival", 1))
        self.assertTrue(app.record_on_site("arrive", 1, source="참가권"))
        self.assertTrue(app.record_on_site("meal", 1))
        app.init_database()
        feed = self.feed()
        self.assertEqual(feed.count('data-action="arrive"'), 2)
        self.assertEqual(feed.count('data-action="cancel-arrival"'), 1)
        self.assertIn("접수 완료 1명", feed)
        self.assertIn("(1234)", feed)
        self.assertNotIn("01098761234", feed)
        self.assertLess(feed.index("참가권"), feed.index("참여 확인 취소"))
        with app.database() as db:
            db.execute("DELETE FROM applications WHERE id=1")
            self.assertEqual(db.execute("SELECT count(*) FROM checkin_events").fetchone()[0], 0)

    def test_backfill_and_guest(self):
        with app.database() as db:
            db.execute("UPDATE applications SET arrived_at='2026-12-17 07:01:02',companion_id=2 WHERE id=1")
            token = app.ticket_path(db, 1).split("/")[-1]
        app.init_database()
        self.assertFalse(app.record_on_site("arrive", 2, companion_ticket="wrong"))
        self.assertTrue(app.record_on_site("arrive", 2, companion_ticket=token, source="동반 참가권"))
        feed = self.feed()
        self.assertIn("접수 완료 2명", feed)
        self.assertIn("16:01:02", feed)
        self.assertIn("기존 기록", feed)
        self.assertIn("동반 참가권", feed)
