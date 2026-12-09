from io import BytesIO
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from openpyxl import load_workbook

import app
from roster import roster_template, read_roster


class CompanionNotices(TestCase):
    def test_import_link_route_and_delivery(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"roster.db"):
            app.init_database()
            workbook = load_workbook(BytesIO(roster_template()))
            sheet = workbook.active
            sheet.append(["동명이인", "01000000001", "활동지원사", "대상", "동반", "이용인", "01000000003"])
            sheet.append(["동명이인", "01000000002", "활동지원사", "미대상", "단독"])
            sheet.append(["이용인", "01000000003", "복지관 이용인", "대상"])
            data = BytesIO()
            workbook.save(data)
            entries, _, _ = read_roster(data.getvalue())
            with self.assertRaises(ValueError):
                app.import_participants(entries[:1])
            self.assertEqual(app.import_participants(entries), (3, 0))
            services = {key: Mock() for key in app.NOTICE_KEYS if key != "receipt_common"}
            with patch.object(app, "providers", {"activity": services, "welfare": {}}), patch.object(app, "separate_activity", True):
                for stage in app.STAGES:
                    with app.database() as db:
                        rows = [r for r in app.notice_rows(db, stage) if not app.notice_problem(r, stage)]
                    self.assertEqual([r["companion_id"] for r in rows], [3, 0])
                    snapshot = app.notice_snapshot(stage, rows)
                    self.assertEqual(app.queue_notices(stage, snapshot, ""), 2)
                    self.assertIsNone(app.queue_notices(stage, snapshot, ""))
                    for mode in ("paired", "solo"):
                        service = services[stage + "_" + mode]
                        service.send_alimtalk.return_value = ("pending", "ref", "2000")
                        service.status.return_value = ("confirmed", "4000")
                        self.assertTrue(app.issue_notice())
                        service.send_alimtalk.assert_called_once()
                        self.assertEqual(len(service.send_alimtalk.call_args.args[1]["#{참가토큰}"]), 43)
                    app.refresh_results()
                    with app.database() as db:
                        self.assertEqual([r["delivery"] for r in app.notice_rows(db, stage) if r["delivery"]], ["confirmed", "confirmed"])
                with app.database() as db:
                    db.execute("DELETE FROM applications WHERE id=3")
                    self.assertIsNone(app.notice_rows(db, "receipt")[0]["companion_id"])

    def test_common_receipt_all_categories_and_accounts(self):
        services = {account: {"receipt_common": Mock()} for account in ("welfare", "activity")}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"), patch.object(
                app, "providers", services), patch.object(app, "separate_activity", True):
            app.init_database()
            app.import_participants([(category, f"0100000000{i}", category, True)
                                     for i, category in enumerate(app.CATEGORIES)])
            app.import_participants([("취소", "01099999999", app.activity_category, True)])
            app.record_on_site("withdraw", 6)
            with app.database() as db:
                ready = [r for r in app.notice_rows(db, "receipt") if not app.notice_problem(r, "receipt")]
                self.assertEqual({r["category"] for r in ready}, set(app.CATEGORIES))
            self.assertEqual(app.queue_notices("receipt", app.notice_snapshot("receipt", ready), ""), 5)
            for account in services.values():
                account["receipt_common"].send_alimtalk.return_value = ("pending", "ref", "2000")
                account["receipt_common"].status.return_value = ("confirmed", "4000")
            for _ in ready:
                self.assertTrue(app.issue_notice())
            self.assertFalse(app.issue_notice())
            app.refresh_notices()
            self.assertEqual(services["activity"]["receipt_common"].send_alimtalk.call_count, 1)
            self.assertEqual(services["welfare"]["receipt_common"].send_alimtalk.call_count, 4)
            with app.database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM notices WHERE status='confirmed'").fetchone()[0], 5)
