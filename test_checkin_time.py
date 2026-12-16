from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

import app


class TicketOpening(TestCase):
    def test_public_ticket_opening_boundary(self):
        with TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder) / "event.db"):
            app.init_database()
            app.insert_participants([("테스트", "01000000000", "기타", True)])
            with app.database() as db:
                path = app.ticket_path(db, 1)
            token = path.split("/")[-1]
            data = urlencode({"step": "arrive", "proof": app.signature("onsite:" + token)})
            with app.ThreadingHTTPServer(("127.0.0.1", 0), app.App) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                client = HTTPConnection(*server.server_address)
                try:
                    for route in (path, "/event"):
                        client.request("GET", route)
                        html = client.getresponse().read().decode()
                        self.assertEqual(html.count('class="venue-panel"'), 1)
                        self.assertIn("p=rl0mlye9HiTDFZnlVxhxWg,86,10,80,Float", html)
                        self.assertIn("p=if77OE2tlS3PZc8xTfWAuQ,160.78,-5.01,80,Float", html)
                        self.assertLess(html.index('src="/invitation.webp'), html.index('class="venue-panel"'))
                        if route == path:
                            self.assertLess(html.index('class="venue-panel"'), html.index('id="personal-ticket" data-live'))
                    with patch.object(app, "datetime", wraps=datetime) as clock:
                        for day, hour, minute, second, enabled in (
                            (13, 23, 59, 59, False), (14, 0, 0, 0, True),
                            (15, 16, 30, 0, True), (16, 23, 59, 59, True),
                            (17, 0, 0, 0, False),
                        ):
                            clock.now.return_value = datetime(2026, 12, day, hour, minute, second, tzinfo=app.KST)
                            client.request("GET", path)
                            page = client.getresponse().read().decode()
                            self.assertEqual('value="arrive">' in page, enabled)
                            self.assertNotIn('<dialog aria-label="현장 담당자 확인">', page)
                            client.request("POST", path, data, {"Content-Type": "application/x-www-form-urlencoded"})
                            client.getresponse().read()
                            with app.database() as db:
                                arrived = db.execute("SELECT arrived_at FROM applications").fetchone()[0]
                                self.assertEqual(bool(arrived), enabled)
                            if enabled:
                                app.record_on_site("cancel-arrival", 1)
                        clock.now.return_value = datetime(2026, 12, 17, 6, 59, 59, tzinfo=timezone.utc)
                        for route in (path, "/arrival/" + token):
                            client.request("GET", route)
                            response = client.getresponse()
                            self.assertIn('value="arrive" disabled', response.read().decode())
                            client.request("POST", route, data, {"Content-Type": "application/x-www-form-urlencoded"})
                            response = client.getresponse()
                            self.assertEqual(response.status, 303)
                            response.read()
                        with app.database() as db:
                            self.assertIsNone(db.execute("SELECT arrived_at FROM applications").fetchone()[0])
                        clock.now.return_value = datetime(2026, 12, 17, 7, tzinfo=timezone.utc)
                        client.request("GET", path)
                        page = client.getresponse().read().decode()
                        self.assertIn('value="arrive">', page)
                        self.assertIn('<dialog aria-label="현장 담당자 확인">', page)
                        headers = {"Content-Type": "application/x-www-form-urlencoded"}
                        for minute, second in ((0, 0), (59, 59)):
                            clock.now.return_value = datetime(2026, 12, 17, 7, minute, second, tzinfo=timezone.utc)
                            client.request("POST", path, data, headers)
                            warning = client.getresponse().read().decode()
                            self.assertIn("담당 선생님께", warning)
                            self.assertIn("취소", warning)
                            self.assertNotIn("/live.js", warning)
                            with app.database() as db:
                                self.assertEqual(tuple(db.execute("SELECT arrived_at,arrival_status FROM applications").fetchone()), (None, "new"))
                                self.assertFalse(app.raffle_candidates(db, False))
                        proof = app.signature("onsite:" + token + ":staff")
                        self.assertIn(proof, warning)
                        client.request("POST", path, urlencode({"step": "staff-arrive", "proof": proof}), headers)
                        client.getresponse().read()
                        with app.database() as db:
                            self.assertIsNotNone(db.execute("SELECT arrived_at FROM applications").fetchone()[0])
                        app.record_on_site("cancel-arrival", 1)
                        clock.now.return_value = datetime(2026, 12, 17, 8, tzinfo=timezone.utc)
                        client.request("GET", path)
                        self.assertNotIn('<dialog aria-label="현장 담당자 확인">', client.getresponse().read().decode())
                        client.request("POST", path, data, headers)
                        client.getresponse().read()
                        with app.database() as db:
                            self.assertIsNotNone(db.execute("SELECT arrived_at FROM applications").fetchone()[0])
                finally:
                    client.close()
                    server.shutdown()
                    thread.join()
