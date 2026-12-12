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
