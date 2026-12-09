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
            services = {key: Mock() for key in app.NOTICE_KEYS if not key.endswith("_common")}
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
        services = {account: {stage + "_common": Mock() for stage in app.STAGES} for account in ("welfare", "activity")}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"), patch.object(
                app, "providers", services), patch.object(app, "separate_activity", True):
            app.init_database()
            app.import_participants([(category, f"0100000000{i}", category, True)
                                     for i, category in enumerate(app.CATEGORIES)])
            app.import_participants([("취소", "01099999999", app.activity_category, True)])
            app.record_on_site("withdraw", 6)
            for stage in app.STAGES:
                with app.database() as db:
                    ready = [r for r in app.notice_rows(db, stage) if not app.notice_problem(r, stage)]
                    self.assertEqual({r["category"] for r in ready}, set(app.CATEGORIES))
                self.assertEqual(app.queue_notices(stage, app.notice_snapshot(stage, ready), ""), 5)
                for account in services.values():
                    account[stage + "_common"].send_alimtalk.return_value = ("pending", "ref", "2000")
                    account[stage + "_common"].status.return_value = ("confirmed", "4000")
                for _ in ready:
                    self.assertTrue(app.issue_notice())
                self.assertFalse(app.issue_notice())
                app.refresh_notices()
                self.assertEqual(services["activity"][stage + "_common"].send_alimtalk.call_count, 1)
                self.assertEqual(services["welfare"][stage + "_common"].send_alimtalk.call_count, 4)
                with app.database() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM notices WHERE status='confirmed' AND stage=?", (stage,)).fetchone()[0], 5)

    def test_template_save_reload_and_clear(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"), patch.object(
                app, "providers", {"welfare": {}, "activity": {}}), patch.dict(app.os.environ, {
                    "SOLAPI_API_KEY": "test", "SOLAPI_API_SECRET": "secret", "SOLAPI_SENDER": "sender",
                    "SOLAPI_PFID": "channel", "SOLAPI_RECEIPT_TEMPLATE_ID": "environment"}):
            app.init_database()
            app.save_notice_template("welfare", "receipt", "approved")
            self.assertEqual(app.providers["welfare"]["receipt_common"].template, "approved")
            app.init_database()
            with app.database() as db:
                self.assertEqual(db.execute("SELECT template FROM notice_templates").fetchone()[0], "approved")
            app.save_notice_template("welfare", "receipt", "")
            self.assertEqual(app.providers["welfare"]["receipt_common"].template, "environment")

    def test_receipt_mode_from_editor_for_every_category(self):
        services = {account: {"receipt_" + mode: Mock() for mode in ("solo", "paired", "common")}
                    for account in ("activity", "welfare")}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"), patch.object(
                app, "providers", services), patch.object(app, "separate_activity", True):
            app.init_database()
            handler = Mock()
            for category in app.CATEGORIES:
                for mode, selected in (("solo", "0"), ("paired", str(app.UNLINKED_COMPANION))):
                    phone = f"010{len(handler.messages_redirect.call_args_list):08d}"
                    app.import_participants([(category, phone, category, True)])
                    with app.database() as db:
                        person_id = str(db.execute("SELECT id FROM applications WHERE phone=?", (phone,)).fetchone()[0])
                    app.App.participant_edit(handler, person_id, {"category": [category], "meal_eligible": ["대상"],
                                                                 "companion": [selected]}, from_receipt=True)
                    handler.messages_redirect.assert_called_with(stage="receipt")
                    with app.database() as db:
                        row = next(r for r in app.notice_rows(db, "receipt") if str(r["id"]) == person_id)
                    self.assertEqual(app.selected_notice_variant(row, "receipt"), "receipt_" + mode)
                    self.assertEqual(app.queue_notices("receipt", app.notice_snapshot("receipt", [row]), person_id), 1)
                    service = services[app.account_for(category)]["receipt_" + mode]
                    service.send_alimtalk.return_value = ("pending", "ref", "2000")
                    self.assertTrue(app.issue_notice())
                    self.assertEqual(service.send_alimtalk.call_args.args[0], phone)

    def test_inline_guest_registration_and_separate_meal(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"):
            app.init_database()
            workbook = load_workbook(BytesIO(roster_template()))
            workbook.active.append(["참가자", "01000000001", "근로지원인", "미대상", None,
                                    "이용인", "01000000002", "대상"])
            data = BytesIO()
            workbook.save(data)
            entries, _, _ = read_roster(data.getvalue())
            self.assertEqual(app.import_participants(entries, count_duplicates=True), (2, 0, 0))
            self.assertEqual(app.import_participants(entries, count_duplicates=True), (0, 0, 1))
            with app.database() as db:
                owner, guest = db.execute("SELECT * FROM applications ORDER BY id").fetchall()
                self.assertEqual(owner["companion_id"], guest["id"])
                token = app.ticket_path(db, owner["id"]).split("/")[-1]
            self.assertFalse(app.record_on_site("meal", guest["id"], companion_ticket=token))
            self.assertTrue(app.record_on_site("arrive", guest["id"], companion_ticket=token))
            self.assertTrue(app.record_on_site("meal", guest["id"], companion_ticket=token))
            self.assertFalse(app.record_on_site("meal", guest["id"]))
            with app.database() as db:
                self.assertEqual(tuple(db.execute("SELECT arrived_at,meal_at FROM applications WHERE id=?",
                                                  (owner["id"],)).fetchone()), (None, None))
                db.execute("UPDATE applications SET companion_id=NULL WHERE id=?", (owner["id"],))
            self.assertTrue(app.record_on_site("cancel-meal", guest["id"]))
            self.assertFalse(app.record_on_site("meal", guest["id"], companion_ticket=token))

    def test_no_phone_registration_and_message_exclusion(self):
        services = {key: Mock() for key in (False, True, "reminder_common", "receipt_common")}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"), patch.object(
                app, "providers", {"welfare": services}), patch.object(app, "separate_activity", False):
            app.init_database()
            workbook = load_workbook(BytesIO(roster_template()))
            workbook.active.append(["참가자", None, "기타", "대상", "동반", "이용인", None, "대상"])
            workbook.active.append(["번호있음", "01000000002", "기타", "대상"])
            stream = BytesIO()
            workbook.save(stream)
            entries, _, _ = read_roster(stream.getvalue())
            self.assertEqual(app.import_participants(entries), (3, 0))
            with app.database() as db:
                guests = db.execute("SELECT * FROM applications WHERE phone=''").fetchall()
                self.assertEqual(len(guests), 2)
            for guest in guests:
                self.assertFalse(app.queue_single_ticket(guest["id"]))
                self.assertTrue(app.record_on_site("arrive", guest["id"]))
                self.assertFalse(app.record_on_site("send-arrival", guest["id"]))
                self.assertTrue(app.record_on_site("meal", guest["id"]))
            self.assertFalse(app.issue_next_ticket(arrival=True))
            self.assertEqual(app.queue_tickets(through_id=3), 1)
            for stage in app.STAGES:
                with app.database() as db:
                    ready = [row for row in app.notice_rows(db, stage) if not app.notice_problem(row, stage)]
                self.assertEqual([row["phone"] for row in ready], ["01000000002"])
                self.assertEqual(app.queue_notices(stage, app.notice_snapshot(stage, ready), ""), 1)

    def test_edit_phone_updates_same_participant(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DB", Path(folder)/"db"):
            app.init_database()
            app.import_participants([("동명", "01000000001", "기타", True), ("동명", "01000000002", "기타", True)])
            app.record_on_site("arrive", 1)
            with app.database() as db:
                ticket = app.ticket_path(db, 1)
            handler = Mock()
            form = {"category": ["기타"], "meal_eligible": ["대상"], "phone": ["010-0000-0003"]}
            app.App.participant_edit(handler, "1", form)
            handler.admin_redirect.assert_called_once()
            form["phone"] = ["01000000002"]
            app.App.participant_edit(handler, "1", form)
            self.assertIn("이미 등록", handler.render.call_args.args[1])
            with app.database() as db:
                row = db.execute("SELECT * FROM applications WHERE id=1").fetchone()
                self.assertEqual(row["phone"], "01000000003")
                self.assertTrue(row["arrived_at"])
                self.assertEqual(app.ticket_path(db, 1), ticket)
            form["phone"] = [""]
            app.App.participant_edit(handler, "1", form)
            with app.database() as db:
                self.assertEqual(db.execute("SELECT phone FROM applications WHERE id=1").fetchone()[0], "")
