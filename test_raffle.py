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
