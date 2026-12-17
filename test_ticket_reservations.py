from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import app


class TicketReservations(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.service = Mock(template="template", channel="channel", sender="sender")
        self.service.send.return_value = ("pending", "reference", "2000")
        self.due = app.CHECK_IN_OPENS_AT.timestamp()
        self.clock = Mock(return_value=self.due - 60)
        for context in (patch.object(app, "DB", Path(folder.name) / "test.db"),
                        patch.object(app, "providers", {"welfare": {False: self.service}, "activity": {}}),
                        patch.object(app, "separate_activity", False),
                        patch.object(app.time, "time", self.clock)):
            context.start()
            self.addCleanup(context.stop)
        app.init_database()
        app.insert_participants([("동명이인", "01000000001", "기타", True),
                                 ("동명이인", "01000000002", "기타", False),
                                 ("번호없음", "", "복지관 이용인", False)])
        with app.database() as db:
            self.rows = db.execute("SELECT * FROM applications ORDER BY id").fetchall()
        self.keys = [app.ticket_fingerprint(row) for row in self.rows]

    def book(self, keys):
        return app.save_ticket_reservation("2026-12-17", "16:00", keys)

    def test_restart_concurrent_dispatch_and_delivery(self):
        self.book(self.keys[:2])
        app.init_database()
        self.assertIn("발송 준비 2명", app.ticket_log())
        self.assertFalse(app.issue_next_ticket())
        self.assertEqual(app.queue_single_ticket(1), 0)
        self.assertEqual(app.queue_tickets(through_id=3), 0)
        self.clock.return_value = self.due
        with ThreadPoolExecutor(3) as pool:
            self.assertEqual(sum(pool.map(lambda _: app.issue_next_ticket(), range(3))), 2)
        sent = [call.args[0] for call in self.service.send.call_args_list]
        self.assertEqual({r["id"] for r in sent}, {1, 2})
        self.assertEqual(len({r["confirmation_token"] for r in sent}), 2)
        self.assertIn("알림톡 결과 대기 2명", app.ticket_log())
        with app.database() as db:
            db.execute("UPDATE applications SET status='confirmed' WHERE id=1")
        self.assertIn("알림톡 수신 성공 1명", app.ticket_log())

    def test_cancel_and_block_duplicate(self):
        for keys in ([], self.keys, ["invalid"]):
            with self.assertRaises(ValueError):
                self.book(keys)
        batch = self.book(self.keys[:2])
        with self.assertRaises(ValueError):
            self.book(self.keys[:1])
        self.assertEqual(app.cancel_ticket_reservation(batch, "1"), 1)
        self.book(self.keys[:1])
        self.assertEqual(app.cancel_ticket_reservation(batch, "all"), 1)
        with self.assertRaises(ValueError):
            app.cancel_ticket_reservation(batch, "all")
        self.clock.return_value = self.due
        self.assertTrue(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket())
        self.assertIn("예약 취소 2명", app.ticket_log())

    def test_changed_and_deleted_excluded(self):
        self.book(self.keys[:2])
        with app.database() as db:
            db.execute("UPDATE applications SET phone='01000000004' WHERE id=1")
            db.execute("DELETE FROM applications WHERE id=2")
        self.clock.return_value = self.due
        self.assertFalse(app.issue_next_ticket())
        self.assertIn("발송 제외 2명", app.ticket_log())
        self.service.send.assert_not_called()

    def test_template_and_expiry(self):
        self.book(self.keys[:1])
        self.service.template = "different"
        self.clock.return_value = self.due
        self.assertFalse(app.issue_next_ticket())
        self.assertIn("템플릿 또는 대상 변경", app.ticket_log())
        self.clock.return_value = self.due - 60
        self.service.template = "template"
        self.book(self.keys[1:2])
        self.clock.return_value = self.due + 86400
        self.assertFalse(app.issue_next_ticket())
        self.assertIn("예약일 종료", app.ticket_log())

    def test_cancel_unclaimed_only(self):
        batch = self.book(self.keys[:2])
        self.clock.return_value = self.due
        self.assertIsNotNone(app.claim_reserved_ticket())
        self.assertEqual(app.cancel_ticket_reservation(batch, "all"), 1)
        app.init_database()
        self.assertFalse(app.issue_next_ticket())
        self.assertIn("발송 결과 확인 필요", app.ticket_log())

    def test_repeat_rounds_preserve_links_and_previous_results(self):
        self.service.send.return_value = ("confirmed", "a", "4000")
        self.book(self.keys[:2])
        with self.assertRaises(ValueError):
            app.save_ticket_reservation("2026-12-17", "16:00", self.keys[:2], repeat=True)
        app.save_ticket_reservation("2026-12-17", "17:00", self.keys[:2], repeat=True)
        self.clock.return_value = self.due
        for _ in range(2):
            self.assertTrue(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket())
        app.init_database()
        self.clock.return_value += 3600
        self.service.send.return_value = ("failed", None, "error")
        for _ in range(2):
            self.assertTrue(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket())
        sent = [c.args[0] for c in self.service.send.call_args_list]
        self.assertEqual([r["confirmation_token"] for r in sent[:2]], [r["confirmation_token"] for r in sent[2:]])
        self.assertIn("알림톡 수신 성공 2명", app.ticket_log())
        self.assertIn("발송 실패 2명", app.ticket_log())

    def test_repeat_now_and_replay_guard(self):
        with app.database() as db:
            db.execute("UPDATE applications SET status='confirmed', confirmation_token='existing' WHERE id=1")
            keys = [app.ticket_round_key(r) for r in app.ticket_round_rows(db) if r["phone"]]
        def submit(repeat):
            return app.save_ticket_reservation("", "", keys, repeat=repeat, immediate=True, from_form=True)
        with self.assertRaises(ValueError):
            submit(False)
        submit(True)
        with self.assertRaises(ValueError):
            submit(True)
        self.assertTrue(app.issue_next_ticket())
        self.assertTrue(app.issue_next_ticket())
        self.assertEqual(self.service.send.call_args_list[0].args[0]["confirmation_token"], "existing")
        self.clock.return_value += 90
        with self.assertRaises(ValueError):
            submit(True)

    def test_insert_earlier_round_and_cancel_just_one_person(self):
        batch = self.book(self.keys[:2])
        app.save_ticket_reservation("", "", self.keys[:2], repeat=True, immediate=True)
        self.assertEqual(app.cancel_ticket_reservation(batch, "1"), 1)
        self.assertTrue(app.issue_next_ticket())
        self.assertTrue(app.issue_next_ticket())
        self.clock.return_value = self.due + 120
        self.assertTrue(app.issue_next_ticket())
        self.assertFalse(app.issue_next_ticket())
        self.assertEqual(self.service.send.call_args.args[0]["id"], 2)
        self.assertIn("결과 미확인", app.ticket_log())
