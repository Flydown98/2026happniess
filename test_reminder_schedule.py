from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import app


class ScheduledReminder(TestCase):
    def test_changes_restart_and_due_claim(self):
        due = app.REMINDER_DAY.replace(hour=10).timestamp()
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "db"), patch.object(
                app, "provider_for", return_value=object()), patch.object(app.time, "time", return_value=due - 60) as now:
            app.init_database()
            app.change_reminder_schedule("10:00", "")
            def schedule():
                with app.database() as db:
                    return db.execute("SELECT * FROM reminder_schedule").fetchone()
            first = schedule()["version"]
            app.change_reminder_schedule("", first, cancel=True)
            self.assertEqual(schedule()["state"], "canceled")
            with self.assertRaises(ValueError):
                app.change_reminder_schedule("10:10", first)
            app.change_reminder_schedule("10:10", schedule()["version"])
            app.import_participants([("가상", "01000000000", app.activity_category, True, "단독"),
                                     ("다른 참가자", "01000000001", "기타", False)])
            app.init_database()
            app.process_due_reminder()
            self.assertEqual(schedule()["state"], "waiting")
            now.return_value = due + 600
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda _: app.process_due_reminder(), range(2)))
            self.assertEqual((schedule()["state"], schedule()["queued"]), ("processed", 2))
            now.return_value = app.REMINDER_END
            self.assertTrue(app.issue_notice())
            with app.database() as db:
                row = db.execute("SELECT status, code FROM notices").fetchone()
                self.assertEqual(tuple(row), ("failed", "전날 안내 예약 기한 종료"))

    def test_selected_date_controls_dispatch_and_expiry(self):
        due = app.datetime(2026, 12, 19, 13, 30, tzinfo=app.KST)
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "db"), patch.object(
                app, "provider_for", return_value=object()), patch.object(app.time, "time", return_value=due.timestamp()-30) as now:
            app.init_database()
            app.import_participants([("예약", "01000000001", "기타", True)])
            for invalid in ("", "2026-02-30", "2026-12-18"):
                with self.assertRaises(ValueError):
                    app.change_reminder_schedule("13:30", "", day=invalid)
            app.change_reminder_schedule("13:30", "", day="2026-12-19")
            app.process_due_reminder()
            with app.database() as db:
                self.assertEqual(db.execute("SELECT state FROM reminder_schedule").fetchone()[0], "waiting")
            now.return_value = due.timestamp()
            app.process_due_reminder()
            with app.database() as db:
                expiry = db.execute("SELECT expires_at FROM notices").fetchone()[0]
                self.assertEqual(expiry, app.datetime(2026, 12, 20, tzinfo=app.KST).timestamp())


class SelectedReminder(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.due = app.REMINDER_DAY.replace(hour=10).timestamp()
        for context in (patch.object(app, "DB", Path(folder.name) / "db"),
                        patch.object(app, "provider_for", return_value=object()),
                        patch.object(app.time, "time", return_value=self.due - 60)):
            self.now = context.start()
            self.addCleanup(context.stop)
        app.init_database()
        app.import_participants([(f"사람{i}", f"0100000000{i}", "기타", True) for i in range(1, 5)])
        with app.database() as db:
            self.keys = [app.recipient_key(r) for r in app.notice_rows(db, "reminder")]

    def test_schedule_board_after_restart_and_cancel(self):
        app.change_reminder_schedule("11:00", "")
        app.save_selected_reminder(None, "10:00", self.keys[:2])
        app.init_database()
        with app.database() as db:
            schedule = db.execute("SELECT * FROM reminder_schedule").fetchone()
            rows = app.notice_rows(db, "reminder")
            summary = app.all_reminder_summary(schedule, rows, app.reminder_jobs(db))
        self.assertIn("현재 예상 2명", summary)
        self.assertIn("앞선 선택 예약 우선", summary)
        self.assertIn("전체 예약 취소 확정", summary)
        self.assertNotIn(rows[0]["phone"], summary)
        app.change_reminder_schedule("", schedule["version"], cancel=True)
        with self.assertRaises(ValueError):
            app.change_reminder_schedule("", schedule["version"], cancel=True)
        self.now.return_value = self.due + 3601
        app.process_due_reminder()
        with app.database() as db:
            current = db.execute("SELECT * FROM reminder_schedule").fetchone()
            self.assertIn("취소 완료", app.all_reminder_summary(current, rows, []))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 2)

    def test_selected_then_all(self):
        app.change_reminder_schedule("11:00", "")
        for invalid in ([], ["unknown"], [self.keys[0], "unknown"]):
            with self.assertRaises(ValueError):
                app.save_selected_reminder(None, "10:00", invalid)
        app.save_selected_reminder(None, "10:00", self.keys[:2])
        with self.assertRaises(ValueError):
            app.save_selected_reminder(None, "10:30", self.keys[1:])
        app.init_database()
        self.now.return_value = self.due
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: app.process_due_reminder(), range(2)))
        with app.database() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT person_id FROM notices ORDER BY 1")], [1, 2])
            self.assertEqual(db.execute("SELECT queued FROM selected_reminders").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT state FROM reminder_schedule").fetchone()[0], "waiting")
        self.now.return_value += 3600
        app.process_due_reminder()
        with app.database() as db:
            self.assertEqual(db.execute("SELECT queued FROM reminder_schedule").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM notices").fetchone()[0], 4)

    def test_no_fallback_to_unselected_people(self):
        app.save_selected_reminder(None, "10:00", self.keys[:3])
        app.save_selected_reminder(None, "10:01", self.keys[3:])
        with app.database() as db:
            version = db.execute("SELECT version FROM selected_reminders ORDER BY due DESC").fetchone()[0]
            db.execute("UPDATE applications SET phone='01011111111' WHERE id=1")
            db.execute("UPDATE applications SET canceled_at=CURRENT_TIMESTAMP WHERE id=2")
            db.execute("DELETE FROM applications WHERE id=3")
        app.cancel_selected_reminder(version)
        self.now.return_value += 120
        app.process_due_reminder()
        with app.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM notices").fetchone()[0], 0)
            self.assertEqual(tuple(db.execute("SELECT state,queued FROM selected_reminders").fetchone()), ("processed", 0))

    def test_reset_one_stage_only(self):
        with app.database() as db:
            db.execute("""UPDATE applications SET status='pending',code='2000',
                       arrived_at='arrival',meal_at='meal' WHERE id=1""")
            for stage in app.STAGES:
                db.execute("""INSERT INTO notices(person_id,stage,account,companion_id,status,code)
                           VALUES(1,?,'welfare',0,'pending','2000')""", (stage,))
        for stage in ("receipt", "ticket", "reminder"):
            with app.database() as db:
                row = app.notice_rows(db, stage)[0]
            proof = app.delivery_snapshot(row, stage)
            self.assertFalse(app.reset_one_delivery(stage, 2, proof))
            self.assertTrue(app.reset_one_delivery(stage, 1, proof))
            self.assertFalse(app.reset_one_delivery(stage, 1, proof))
        with app.database() as db:
            row = db.execute("SELECT status,arrived_at,meal_at FROM applications WHERE id=1").fetchone()
            self.assertEqual(tuple(row), ("new", "arrival", "meal"))
            self.assertEqual(db.execute("SELECT count(*) FROM notices").fetchone()[0], 0)

    def test_no_reset_during_dispatch_or_after_status_change(self):
        with app.database() as db:
            db.execute("UPDATE applications SET status='pending' WHERE id=1")
            old = app.delivery_snapshot(app.notice_rows(db, "ticket")[0], "ticket")
            db.execute("UPDATE applications SET status='confirmed' WHERE id=1")
        self.assertFalse(app.reset_one_delivery("ticket", 1, old))
        for state in ("queued", "sending"):
            with app.database() as db:
                db.execute("UPDATE applications SET status=? WHERE id=1", (state,))
                current = app.delivery_snapshot(app.notice_rows(db, "ticket")[0], "ticket")
            self.assertFalse(app.reset_one_delivery("ticket", 1, current))

    def test_six_selected_five_queued_and_legacy_history(self):
        app.import_participants([("추가5", "01000000005", "기타", True),
                                 ("추가6", "01000000006", "기타", True)])
        with app.database() as db:
            people = app.notice_rows(db, "reminder")
        app.save_selected_reminder(None, "10:00", [app.recipient_key(r) for r in people])
        with app.database() as db:
            app.enqueue_notices(db, "reminder", [people[0]])
            db.execute("UPDATE notices SET status='pending',code='2000'")
        self.now.return_value = self.due
        app.process_due_reminder()
        with app.database() as db:
            people = app.notice_rows(db, "reminder")
            self.assertEqual(sum(r["delivery"] == "queued" for r in people), 5)
            self.assertEqual(db.execute("SELECT queued FROM selected_reminders").fetchone()[0], 5)
        def panel():
            return app.App.selected_reminder_panel(None, [], app.REMINDER_DAY.date(), people)
        self.assertIn("제외 · 기존 발송 기록 · 알림톡 결과 대기", panel())
        with app.database() as db:
            db.execute("UPDATE selected_reminders SET audit=NULL")
        legacy = panel()
        self.assertIn("선택 6명 · 대기열 등록 5명 · 제외 1명", legacy)
        self.assertIn("즉시 발송 기록 · 2000", legacy)
        self.assertIn("개인별 처리 기록이 없어", legacy)
        self.assertNotIn("제외 · 기존 발송 기록", legacy)
        for r in people:
            self.assertIn(f"{r['name']} ({r['phone'][-4:]})", legacy)
            self.assertNotIn(r["phone"], legacy)

    def test_changed_recipient_still_identified_but_not_sent(self):
        app.save_selected_reminder(None, "10:00", self.keys[:2])
        with app.database() as db:
            db.execute("UPDATE applications SET phone='01099999999' WHERE id=1")
            db.execute("UPDATE applications SET canceled_at=CURRENT_TIMESTAMP WHERE id=2")
        self.now.return_value = self.due
        app.process_due_reminder()
        with app.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 0)
            db.execute("UPDATE applications SET canceled_at=NULL")
            people = app.notice_rows(db, "reminder")
        panel = app.App.selected_reminder_panel(None, [], app.REMINDER_DAY.date(), people)
        self.assertIn("사람1 (9999)", panel)
        self.assertIn("제외 · 전화번호", panel)
        self.assertIn("제외 · 참여 취소", panel)
