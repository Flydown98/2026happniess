from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import app


class RaffleTest(TestCase):
    def test_current_attendance_and_duplicate_requests(self):
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "test.db"):
            app.init_database()
            app.insert_participants([("테스트", f"0100000000{i}", "기타", True) for i in range(1, 5)])
            with app.database() as db:
                db.execute("UPDATE applications SET status='confirmed', confirmed_at=CURRENT_TIMESTAMP")
            self.assertEqual(app.draw_winner(1), "empty")
            for i in (1, 2, 3):
                app.record_on_site("arrive", i)
            app.record_on_site("withdraw", 2)
            app.record_on_site("cancel-arrival", 3)
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(app.draw_winner, [1, 1]), ["drawn", "already-drawn"])
            app.init_database()
            self.assertEqual(app.draw_winner(2), "empty")
            app.record_on_site("arrive", 4)
            self.assertEqual(app.draw_winner(2), "drawn")
            with app.database() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT person_id FROM raffle_winners ORDER BY round")], [1, 4])

    def test_rolling_screen_uses_current_checked_in_pool(self):
        import json
        from unittest.mock import Mock
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "roster"):
            app.init_database()
            for i, name in enumerate(("참석자", "미참석자", "늦은참석자"), 1):
                app.insert_participants([(name, f"0100000000{i}", "기타", True)])
            handler = Mock()
            def displayed():
                app.App.raffle_state(handler, False)
                return json.loads(handler.respond.call_args.args[1])["candidates"]
            app.record_on_site("arrive", 1)
            self.assertEqual(app.draw_winner(1, operation="start"), "rolling")
            self.assertEqual(displayed(), ["참석자"])
            app.record_on_site("arrive", 3)
            app.record_on_site("cancel-arrival", 1)
            self.assertEqual(displayed(), ["늦은참석자"])
            self.assertEqual(app.draw_winner(1, operation="stop"), "drawn")
            app.record_on_site("arrive", 1)
            self.assertEqual(app.draw_winner(2, operation="start"), "rolling")
            self.assertEqual(displayed(), ["참석자"])

    def test_auto_draw_once_on_current_pool_and_lock_until_fanfare_ends(self):
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "db"), \
                patch.object(app.time, "time", return_value=100) as clock, \
                patch.object(app, "schedule_draw") as schedule:
            app.init_database()
            app.insert_participants([("가", "01000000001", "기타", True), ("나", "01000000002", "기타", True)])
            app.record_on_site("arrive", 1)
            self.assertEqual(app.draw_winner(1, operation="auto"), "rolling")
            self.assertEqual(app.draw_winner(1, operation="auto"), "already-drawn")
            schedule.assert_called_once()
            demo, epoch, number, start = schedule.call_args.args
            self.assertEqual(start, 101000)
            app.record_on_site("arrive", 2)
            app.record_on_site("cancel-arrival", 1)
            clock.return_value = (start + app.RAFFLE_PICK_MS) / 1000
            self.assertEqual(app.draw_winner(number, demo, epoch, "stop", start), "drawn")
            self.assertEqual(app.draw_winner(number, demo, epoch, "stop", start), "already-drawn")
            with app.database() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT person_id FROM raffle_winners")], [2])
            app.record_on_site("arrive", 1)
            clock.return_value = (start + 6000) / 1000
            self.assertEqual(app.draw_winner(2, operation="auto"), "already-drawn")
            clock.return_value = (start + app.RAFFLE_END_MS) / 1000
            self.assertEqual(app.draw_winner(2, operation="auto"), "rolling")
