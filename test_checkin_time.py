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
                    with patch.object(app, "datetime", wraps=datetime) as clock:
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
                        self.assertIn('value="arrive">', client.getresponse().read().decode())
                        client.request("POST", path, data, {"Content-Type": "application/x-www-form-urlencoded"})
                        client.getresponse().read()
                        with app.database() as db:
                            self.assertIsNotNone(db.execute("SELECT arrived_at FROM applications").fetchone()[0])
                finally:
                    client.close()
                    server.shutdown()
                    thread.join()
