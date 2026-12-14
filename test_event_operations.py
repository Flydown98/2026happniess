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

    def test_changed_phone_invalidates_confirmation_and_queue(self):
        self.service.template = "original"
        app.providers["welfare"]["receipt_common"] = self.service
        rows = self.rows()
        snapshot = app.bulk_snapshot(rows)
        single = app.bulk_snapshot(rows[:1])
        receipt = app.notice_snapshot("receipt", rows[:1])
        self.assertEqual(app.queue_notices("receipt", receipt, "1"), 1)
        self.assertEqual(app.queue_single_ticket(1, single), 1)
        app.record_on_site("arrive", 1)
        with app.database() as db:
            db.execute("UPDATE applications SET phone='01000000003' WHERE id=1")
        self.assertIsNone(app.queue_tickets(through_id=2, expected=snapshot))
        self.assertEqual(app.queue_single_ticket(1, single), 0)
        self.assertIsNone(app.queue_notices("receipt", receipt, "1"))
        self.assertFalse(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket(arrival=True))
        self.assertFalse(app.issue_notice())
        self.service.send.assert_not_called()
        self.service.send_alimtalk.assert_not_called()

    def test_template_changed_after_confirmation(self):
        self.service.template = "initial"
        app.providers["welfare"]["reminder_common"] = self.service
        signature = app.notice_snapshot("reminder", self.rows())
        self.assertEqual(app.queue_notices("reminder", signature, ""), 2)
        self.service.template = "replacement"
        self.assertTrue(app.issue_notice())
        self.service.send_alimtalk.assert_not_called()
        with app.database() as db:
            self.assertEqual(db.execute("SELECT status FROM notices WHERE person_id=1").fetchone()[0], "failed")

    def test_two_editors_cannot_overwrite_meal_setting(self):
        version = app.participant_version(self.rows()[0])
        with app.database() as db:
            db.execute("UPDATE applications SET meal_eligible=0 WHERE id=1")
        handler = Mock()
        app.App.participant_edit(handler, "1", {"version": [version], "category": ["기타"],
                                                "meal_eligible": ["대상"], "phone": ["01000000003"]})
        self.assertEqual(handler.render.call_args.args[2], 409)
        self.assertEqual(self.rows()[0]["meal_eligible"], 0)
        self.assertEqual(self.rows()[0]["phone"], "01000000001")

    def test_combined_roles_import_edit_and_single_delivery(self):
        from roster import read_roster, roster_template, STAFF_ROLES
        with app.database() as db:
            db.execute("UPDATE applications SET category='근로지원인' WHERE id=1")
        workbook = load_workbook(BytesIO(roster_template()))
        for role in reversed(STAFF_ROLES):
            workbook.active.append(["동명이인", "010-0000-0001", role, "대상"])
        data = BytesIO()
        workbook.save(data)
        entries, duplicates, _ = read_roster(data.getvalue())
        self.assertEqual((len(entries), duplicates), (1, 2))
        self.assertEqual(app.import_participants(entries), (0, 1))
        self.assertEqual(app.import_participants(entries), (0, 0))
        first, second = self.rows()
        self.assertEqual(first["category"], " / ".join(STAFF_ROLES))
        self.assertEqual(second["category"], "기타")
        self.assertEqual(app.account_for(first["category"]), "activity")
        self.service.send.return_value = ("confirmed", "demo", "4000")
        self.assertEqual(app.queue_tickets(through_id=1), 1)
        self.assertTrue(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket())
        self.assertEqual(self.rows()[0]["ticket_account"], "activity")
        self.service.send.assert_called_once()
        app.record_on_site("arrive", 1)
        app.record_on_site("meal", 1)
        app.App.participant_edit(Mock(), "1", {"category": list(STAFF_ROLES[1:]), "meal_eligible": ["대상"]})
        edited = self.rows()[0]
        self.assertEqual(app.account_for(edited["category"]), "welfare")
        self.assertEqual(edited["ticket"], first["ticket"])
        self.assertTrue(edited["meal_at"])
        self.assertEqual(self.rows()[0]["category"], " / ".join(STAFF_ROLES[1:]))
