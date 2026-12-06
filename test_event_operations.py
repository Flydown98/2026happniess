import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

import app
from roster import roster_report


class EventOperations(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = Mock()
        for override in (patch.object(app, "DB", Path(directory.name) / "event.db"),
                         patch.object(app, "separate_activity", True),
                         patch.object(app, "providers", {key: {False: self.service, True: self.service}
                                                         for key in ("welfare", "activity")})):
            override.start()
            self.addCleanup(override.stop)
        app.init_database()
        app.insert_participants([("동명이인", "01000000001", "기타", True),
                                 ("동명이인", "01000000002", "기타", False)])

    def rows(self):
        with app.database() as db:
            return db.execute("SELECT * FROM applications ORDER BY id").fetchall()

    def test_bulk_requires_same_people_and_paying_accounts(self):
        snapshot = app.bulk_snapshot(self.rows())
        with app.database() as db:
            db.execute("UPDATE applications SET category = ? WHERE id = 1", (app.activity_category,))
        self.assertIsNone(app.queue_tickets(through_id=2, expected=snapshot))
        self.assertEqual([row["status"] for row in self.rows()], ["new", "new"])
        valid = app.bulk_snapshot(self.rows())
        self.assertEqual(app.queue_tickets(through_id=2, expected=valid), 2)
        self.assertIsNone(app.queue_tickets(through_id=2, expected=valid))

    def test_pending_is_only_resent_after_verified_failure(self):
        with app.database() as db:
            db.execute("UPDATE applications SET status='pending', reference='mock', ticket_attempt_at=1")
        self.service.status.return_value = (None, "2000")
        self.assertEqual(app.queue_single_ticket(1), 0)
        self.service.status.side_effect = TimeoutError
        self.assertEqual(app.queue_single_ticket(1), 0)
        self.service.status.side_effect = None
        self.service.status.return_value = ("confirmed", "4000")
        self.assertEqual(app.queue_single_ticket(1), 0)
        self.service.status.return_value = ("failed", "3109")
        self.assertEqual(app.queue_single_ticket(2), 1)
        self.assertEqual([row["status"] for row in self.rows()], ["confirmed", "queued"])

    def test_double_taps_and_export(self):
        self.assertFalse(app.record_on_site("meal", 1))
        with ThreadPoolExecutor(max_workers=12) as pool:
            for action in ("arrive", "meal"):
                results = list(pool.map(lambda _: app.record_on_site(action, 1), range(24)))
                self.assertEqual(results.count(True), 1)
        app.record_on_site("arrive", 2)
        self.assertFalse(app.record_on_site("meal", 2))
        app.record_on_site("withdraw", 2)
        self.assertFalse(app.record_on_site("arrive", 2))
        workbook = load_workbook(BytesIO(roster_report(self.rows(), datetime.now(app.KST))))
        self.addCleanup(workbook.close)
        report = workbook["전체 명단"]
        self.assertEqual((report["E2"].value, report["H2"].value), ("참석", "수령"))
        self.assertEqual((report["E3"].value, report["G3"].value), ("참여 취소", "미대상"))
