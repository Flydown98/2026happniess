import gzip
import hmac
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from roster import CATEGORY_OPTIONS, STAFF_GROUPS, affiliation, UNLINKED_COMPANION, CATEGORIES, MAX_UPLOAD, MEAL_OPTIONS, participant, participant_options, read_roster, roster_report, roster_template, attendance_status
from solapi import Solapi

KST = timezone(timedelta(hours=9))
CHECK_IN_TEST_START = datetime(2026, 12, 14, tzinfo=KST)
CHECK_IN_OPENS_AT = datetime(2026, 12, 17, 16, tzinfo=KST)
ROOT = Path(__file__).resolve().parent
VENUE_PANEL = (ROOT / "venue.html").read_text(encoding="utf-8")
EVENT_PAGE = (ROOT / "event.html").read_text(encoding="utf-8").replace("<!-- venue-panel -->", VENUE_PANEL).encode()
DB = Path(os.environ.get("DB_PATH", ROOT / "data" / "applications.sqlite3"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
ticket_domain = railway_domain or "2026happniess-production.up.railway.app"
separate_setting = os.environ.get("SOLAPI_SEPARATE_ACTIVITY", "").strip().lower()
if separate_setting not in ("", "0", "1", "false", "true"):
    raise ValueError("SOLAPI_SEPARATE_ACTIVITY must be true or false")
separate_activity = separate_setting in ("true", "1")
activity_category = CATEGORIES[0]
account_labels = {"welfare": "복지관 계정", "activity": "활동지원사 계정"}


def solapi_credentials(prefix):
    suffixes = ("API_KEY", "API_SECRET", "SENDER", "PFID")
    return [os.environ.get(prefix + suffix, "").strip() for suffix in suffixes]


STAGES = {"receipt": "접수완료", "reminder": "전날 안내"}
NOTICE_KEYS = {f"{stage}_{mode}": f"{stage}_{mode}_TEMPLATE_ID".upper()
               for stage in STAGES for mode in ("solo", "paired")}
NOTICE_KEYS.update({stage + "_common": stage.upper() + "_TEMPLATE_ID" for stage in STAGES})


NOTICE_NAV = """<nav class="admin-tabs" aria-label="알림톡 종류"><a href="/admin/messages">참가권·도착</a>
    <a href="/admin/messages?stage=receipt">접수완료</a><a href="/admin/messages?stage=reminder">전날 안내</a><a href="/admin/messages?stage=schedules">전날 안내 예약 관리</a>
    <a href="/admin/messages?stage=ticket-log">초대장 예약 로그</a></nav>"""


def load_solapi(prefix):
    values = solapi_credentials(prefix)
    if not all(values):
        return {}
    return {
        arrival: Solapi(*values, template)
        for arrival, key in ((False, "TEMPLATE_ID"), (True, "ARRIVAL_TEMPLATE_ID"), *NOTICE_KEYS.items())
        if (template := os.environ.get(prefix + key, "").strip())
    }


providers = {"welfare": load_solapi("SOLAPI_"), "activity": load_solapi("SOLAPI_ACTIVITY_")}
test_template = os.environ.get("SOLAPI_TEST_TEMPLATE_ID", "")
test_credentials = solapi_credentials("SOLAPI_")
test_provider = Solapi(*test_credentials, test_template) if test_template and all(test_credentials) else None
if separate_activity and os.environ.get("SOLAPI_API_KEY") == os.environ.get("SOLAPI_ACTIVITY_API_KEY"):
    providers["activity"] = {}


template_lock = threading.Lock()


def template_prefix(account):
    return "SOLAPI_ACTIVITY_" if account == "activity" else "SOLAPI_"


def template_service(account, template):
    credentials = solapi_credentials(template_prefix(account))
    if account == "activity" and credentials[0] == solapi_credentials("SOLAPI_")[0]:
        return None
    return Solapi(*credentials, template) if all(credentials) else None


def apply_notice_template(account, stage, template):
    key = stage + "_common" if stage in STAGES else stage
    template = template or os.environ.get(template_prefix(account) + NOTICE_KEYS[key], "").strip()
    configured = providers[account].copy()
    configured.pop(key, None)
    if template and (service := template_service(account, template)):
        configured[key] = service
    providers[account] = configured


def save_notice_template(account, stage, template):
    valid_setting = stage in STAGES or (stage in NOTICE_KEYS and not stage.endswith("_common"))
    if not valid_setting or account not in (("welfare", "activity") if separate_activity else ("welfare",)):
        raise ValueError("계정과 알림톡 종류를 확인해 주세요.")
    if template and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", template):
        raise ValueError("솔라피 템플릿 상세에서 복사한 템플릿 ID를 입력하세요.")
    with template_lock:
        with database() as db:
            if template:
                db.execute("INSERT OR REPLACE INTO notice_templates(account,stage,template) VALUES(?,?,?)",
                           (account, stage, template))
            else:
                db.execute("DELETE FROM notice_templates WHERE account=? AND stage=?", (account, stage))
        apply_notice_template(account, stage, template)


def account_for(category):
    if not separate_activity:
        return "welfare"
    if category not in CATEGORY_OPTIONS:
        return None
    return "activity" if activity_category in category.split(" / ") else "welfare"


def provider_for(category, arrival=False):
    return providers.get(account_for(category), {}).get(arrival)


def sendable_categories(arrival=False):
    return tuple(category or "" for category in (*CATEGORY_OPTIONS, None) if provider_for(category, arrival))

session_key = secrets.token_bytes(32)
SESSION_TTL = 8 * 60 * 60
TICKET_RETRY_SECONDS = 60
send_ready = threading.Event()
sender = None
csrf = secrets.token_urlsafe(32)
labels = {
    "new": "발송 전", "queued": "발송 대기", "sending": "발송 요청 중", "pending": "알림톡 결과 대기",
    "confirmed": "알림톡 수신 성공", "failed": "발송 실패", "unknown": "발송 결과 확인 필요",
}


@contextmanager
def database():
    connection = sqlite3.connect(DB)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


PARTICIPANT_COLUMNS = {
    "category": "TEXT",
    "meal_eligible": "INTEGER NOT NULL DEFAULT 1",
    "ticket_account": "TEXT",
    "arrival_account": "TEXT",
    "canceled_at": "TEXT",
    "ticket_attempt_at": "INTEGER",
    "companion_id": "INTEGER",
}

APPLICATIONS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        phone TEXT NOT NULL,
        ticket TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'new',
        reference TEXT,
        code TEXT,
        confirmed_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        confirmation_token TEXT,
        completed_at TEXT,
        arrived_at TEXT,
        meal_at TEXT,
        arrival_status TEXT NOT NULL DEFAULT 'new',
        arrival_reference TEXT,
        arrival_code TEXT,
        category TEXT,
        meal_eligible INTEGER NOT NULL DEFAULT 1,
        ticket_account TEXT,
        arrival_account TEXT,
        canceled_at TEXT,
        ticket_attempt_at INTEGER,
        UNIQUE (name, phone)
    )
"""


def init_database():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS raffle_winners (
            round INTEGER PRIMARY KEY, person_id INTEGER NOT NULL UNIQUE,
            drawn_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        if "passed" not in {r["name"] for r in db.execute("PRAGMA table_info(raffle_winners)")}:
            db.execute("ALTER TABLE raffle_winners ADD COLUMN passed INTEGER NOT NULL DEFAULT 0")
        db.execute("CREATE TABLE IF NOT EXISTS raffle_sessions(mode TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
        db.executemany("INSERT OR IGNORE INTO raffle_sessions(mode,epoch) VALUES (?, 1)", [("live",), ("demo",)])
        if "rolling" not in {r["name"] for r in db.execute("PRAGMA table_info(raffle_sessions)")}:
            db.execute("ALTER TABLE raffle_sessions ADD COLUMN rolling INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE raffle_sessions ADD COLUMN stopped_ms INTEGER NOT NULL DEFAULT 0")
        if "start_ms" not in {r["name"] for r in db.execute("PRAGMA table_info(raffle_sessions)")}:
            db.execute("ALTER TABLE raffle_sessions ADD COLUMN start_ms INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE raffle_sessions SET rolling=0")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_winners (
            round INTEGER PRIMARY KEY, person_id INTEGER NOT NULL UNIQUE, passed INTEGER NOT NULL DEFAULT 0,
            drawn_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute(APPLICATIONS_SCHEMA)
        phone_is_unique = db.execute("""
            SELECT 1 FROM pragma_index_list('applications') AS indexes
            WHERE indexes.[unique] AND (
                SELECT group_concat(name, ',') FROM pragma_index_info(indexes.name)
            ) = 'phone'
        """).fetchone()
        schema = db.execute("SELECT sql FROM sqlite_master WHERE name = 'applications'").fetchone()[0]
        if phone_is_unique or "AUTOINCREMENT" not in schema.upper():
            previous = {row["name"] for row in db.execute("PRAGMA table_info(applications)")}
            db.execute("ALTER TABLE applications RENAME TO applications_previous")
            db.execute(APPLICATIONS_SCHEMA)
            retained = ", ".join(
                row["name"] for row in db.execute("PRAGMA table_info(applications)") if row["name"] in previous
            )
            db.execute(f"INSERT INTO applications ({retained}) SELECT {retained} FROM applications_previous")
            db.execute("DROP TABLE applications_previous")
        existing = {row["name"] for row in db.execute("PRAGMA table_info(applications)")}
        for column, kind in PARTICIPANT_COLUMNS.items():
            if column not in existing:
                db.execute(f"ALTER TABLE applications ADD COLUMN {column} {kind}")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS application_confirmation ON applications(confirmation_token)")
        db.execute("""
            UPDATE applications SET ticket_attempt_at = unixepoch()
            WHERE ticket_attempt_at IS NULL AND status IN ('sending', 'pending', 'unknown')
        """)
        db.execute("""CREATE TABLE IF NOT EXISTS checkin_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, person_id INTEGER NOT NULL,
            action TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS checkin_person ON checkin_events(person_id)")
        db.execute("""CREATE TRIGGER IF NOT EXISTS remove_checkin_events AFTER DELETE ON applications
            BEGIN DELETE FROM checkin_events WHERE person_id=OLD.id; END""")
        db.execute("""INSERT INTO checkin_events(person_id,action,source,created_at)
            SELECT id,'arrive','기존 기록',arrived_at FROM applications a
            WHERE arrived_at IS NOT NULL AND canceled_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM checkin_events WHERE person_id=a.id)
            ORDER BY arrived_at,id""")
        db.execute("""CREATE TABLE IF NOT EXISTS notices (
            person_id INTEGER NOT NULL, stage TEXT NOT NULL, companion_id INTEGER NOT NULL,
            account TEXT NOT NULL, status TEXT NOT NULL, reference TEXT, code TEXT,
            PRIMARY KEY(person_id, stage))""")
        db.execute("""CREATE TABLE IF NOT EXISTS ticket_reservations (
            batch TEXT NOT NULL, person_id INTEGER NOT NULL, ticket TEXT NOT NULL,
            fingerprint TEXT NOT NULL, due INTEGER NOT NULL, created INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting', reason TEXT, changed INTEGER,
            PRIMARY KEY(batch,person_id))""")
        if "repeat_ok" not in {r["name"] for r in db.execute("PRAGMA table_info(ticket_reservations)")}:
            db.execute("ALTER TABLE ticket_reservations ADD COLUMN repeat_ok INTEGER NOT NULL DEFAULT 0")
        db.execute("DROP INDEX IF EXISTS ticket_waiting_person")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ticket_waiting_time
                      ON ticket_reservations(person_id,due) WHERE state='waiting'""")
        db.execute("CREATE INDEX IF NOT EXISTS ticket_attempt_history ON ticket_reservations(person_id)")
        db.execute("""CREATE INDEX IF NOT EXISTS ticket_dispatch
                      ON ticket_reservations(state,due,person_id)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_ticket_reservation
            AFTER UPDATE OF phone,name,category,canceled_at,companion_id ON applications
            WHEN NEW.phone IS NOT OLD.phone OR NEW.category IS NOT OLD.category
              OR NEW.name IS NOT OLD.name OR NEW.companion_id IS NOT OLD.companion_id
              OR NEW.canceled_at IS NOT NULL
            BEGIN
              UPDATE ticket_reservations SET state='excluded',changed=unixepoch(),
                reason=CASE WHEN NEW.canceled_at IS NOT NULL THEN '참여 취소' ELSE '참가자 정보 변경 · 다시 예약하세요' END
                WHERE person_id=OLD.id AND state='waiting';
            END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS delete_ticket_reservation
            AFTER DELETE ON applications BEGIN
              UPDATE ticket_reservations SET state='excluded',changed=unixepoch(),reason='명단 삭제'
                WHERE person_id=OLD.id AND state='waiting';
            END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS log_ticket_delivery
            AFTER UPDATE OF status ON applications WHEN OLD.status IN ('sending','pending','unknown')
            BEGIN
              UPDATE ticket_reservations SET state=CASE WHEN NEW.status IN ('new','queued') THEN 'unresolved'
                  ELSE NEW.status END, changed=unixepoch(), reason=COALESCE(NEW.code, OLD.code)
                WHERE ticket=OLD.ticket AND state=OLD.status;
            END""")
        db.execute("""CREATE TABLE IF NOT EXISTS selected_reminders (
            version TEXT PRIMARY KEY, due INTEGER NOT NULL, recipients TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting', queued INTEGER NOT NULL DEFAULT 0)""")
        if "audit" not in {r["name"] for r in db.execute("PRAGMA table_info(selected_reminders)")}:
            db.execute("ALTER TABLE selected_reminders ADD COLUMN audit TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS reminder_schedule (
            id INTEGER PRIMARY KEY CHECK(id=1), due INTEGER NOT NULL, state TEXT NOT NULL,
            version TEXT NOT NULL, queued INTEGER NOT NULL DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS notice_templates (
            account TEXT NOT NULL, stage TEXT NOT NULL, template TEXT NOT NULL, PRIMARY KEY(account, stage))""")
        if "scope" not in {r["name"] for r in db.execute("PRAGMA table_info(reminder_schedule)")}:
            db.execute("ALTER TABLE reminder_schedule ADD COLUMN scope TEXT NOT NULL DEFAULT 'activity'")
        if "variant" not in {r["name"] for r in db.execute("PRAGMA table_info(notices)")}:
            db.execute("ALTER TABLE notices ADD COLUMN variant TEXT")
        if "expires_at" not in {r["name"] for r in db.execute("PRAGMA table_info(notices)")}:
            db.execute("ALTER TABLE notices ADD COLUMN expires_at INTEGER")
        if "template_id" not in {r["name"] for r in db.execute("PRAGMA table_info(notices)")}:
            db.execute("ALTER TABLE notices ADD COLUMN template_id TEXT")
        db.execute("UPDATE notices SET status='unknown' WHERE status='sending'")
        db.execute("""CREATE TRIGGER IF NOT EXISTS cancel_changed_recipient
            AFTER UPDATE OF phone, category, canceled_at ON applications
            WHEN NEW.phone IS NOT OLD.phone OR NEW.category IS NOT OLD.category OR NEW.canceled_at IS NOT NULL
            BEGIN
                UPDATE notices SET status='failed', code='참가자 정보 변경 · 다시 확인 필요'
                    WHERE person_id=NEW.id AND status='queued';
                UPDATE applications SET
                    status=CASE WHEN status!='queued' THEN status WHEN ticket_attempt_at IS NULL THEN 'new' ELSE 'unknown' END,
                    arrival_status=CASE WHEN arrival_status='queued' THEN 'new' ELSE arrival_status END
                    WHERE id=NEW.id AND (status='queued' OR arrival_status='queued');
            END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS remove_companion AFTER DELETE ON applications BEGIN
            UPDATE applications SET companion_id=NULL WHERE companion_id=OLD.id;
            DELETE FROM notices WHERE person_id=OLD.id;
        END""")
        db.execute("DROP TRIGGER IF EXISTS reset_companion")
        db.execute("""CREATE TRIGGER reset_companion AFTER UPDATE OF category ON applications
            WHEN OLD.category='복지관 이용인' AND OLD.category IS NOT NEW.category BEGIN
            UPDATE applications SET companion_id=NULL WHERE companion_id=NEW.id;
        END""")
        for column in ("status", "arrival_status"):
            db.execute(f"UPDATE applications SET {column} = 'unknown' WHERE {column} = 'sending'")


def import_participants(entries, update_existing=False, *, count_duplicates=False):
    inserted = 0
    with database() as db:
        links = []
        changed = set()
        for name, phone, category, meal_eligible, *link in entries:
            inserted_row = db.execute("""
                INSERT INTO applications (name, phone, ticket, category, meal_eligible)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(name, phone) DO NOTHING
            """, (name, phone, secrets.token_hex(8).upper(), category, meal_eligible)).rowcount
            inserted += inserted_row
            if not inserted_row and phone and category in STAFF_GROUPS:
                previous = db.execute("SELECT category FROM applications WHERE name=? AND phone=?", (name, phone)).fetchone()[0]
                if previous in STAFF_GROUPS:
                    category = affiliation(previous + "/" + category)
                    if category != previous:
                        db.execute("UPDATE applications SET category=? WHERE name=? AND phone=?", (category, name, phone))
                        changed.add((name, phone))
            if not inserted_row and update_existing:
                modified = db.execute("""
                    UPDATE applications SET category = ?, meal_eligible = ?
                    WHERE name = ? AND phone = ? AND (category IS NOT ? OR meal_eligible != ?)
                """, (category, meal_eligible, name, phone, category, meal_eligible)).rowcount
                if modified:
                    changed.add((name, phone))
            if link and (inserted_row or update_existing):
                links.append((name, phone, link, inserted_row))
        primary_inserts = inserted
        for name, phone, link, new in links:
            companion = 0
            if list(link) == ["동반"]:
                companion = UNLINKED_COMPANION
            elif link[0] == "동반":
                identity = tuple(link[1:3])
                if (name, phone) == identity:
                    raise ValueError(f"{name}님은 본인을 동반 이용인으로 지정할 수 없습니다.")
                guest = db.execute("SELECT * FROM applications WHERE name=? AND phone=?", identity).fetchone()
                if guest is None:
                    if len(link) != 4:
                        raise ValueError(f"{identity[0]}님을 새로 등록하려면 동반 이용인 도시락 대상을 선택하세요.")
                    companion = db.execute("""INSERT INTO applications(name,phone,ticket,category,meal_eligible)
                        VALUES(?,?,?,'복지관 이용인',?) RETURNING id""",
                        (*identity, secrets.token_hex(8).upper(), link[3])).fetchone()["id"]
                    inserted += 1
                else:
                    if not identity[1] and not db.execute("""SELECT 1 FROM applications
                        WHERE name=? AND phone=? AND companion_id=?""", (name, phone, guest["id"])).fetchone():
                        raise ValueError(f"번호 없는 {identity[0]}님이 이미 등록되어 있습니다. 동명이인 여부를 확인하고 정보 수정에서 직접 연결해 주세요.")
                    if guest["category"] != "복지관 이용인" or guest["canceled_at"]:
                        raise ValueError(f"{identity[0]}님의 등록 구분과 참여 취소 여부를 확인하세요.")
                    if len(link) == 4 and link[3] != guest["meal_eligible"]:
                        raise ValueError(f"{identity[0]}님의 도시락 여부가 명단과 다릅니다. 이용인 정보를 확인하거나 H열을 비워 주세요.")
                    companion = guest["id"]
            modified = db.execute("""UPDATE applications SET companion_id=? WHERE name=? AND phone=?
                AND companion_id IS NOT ?""", (companion, name, phone, companion)).rowcount
            if modified and not new:
                changed.add((name, phone))
    if count_duplicates:
        return inserted, len(changed), len(entries) - primary_inserts - len(changed)
    return inserted, len(changed)


def insert_participants(entries):
    return import_participants(entries)[0]


RAFFLE_POOL = """FROM applications a WHERE a.arrived_at IS NOT NULL AND a.canceled_at IS NULL
    AND NOT EXISTS (SELECT 1 FROM raffle_winners w WHERE w.person_id=a.id)"""


DEMO_PLAYERS = {1: "김하늘(1001)", 2: "이봄(2002)", 3: "박지우(3003)", 4: "최가람(4004)", 5: "한별(5005)"}


def raffle_candidates(db, demo):
    if demo:
        used = {r[0] for r in db.execute("SELECT person_id FROM demo_winners")}
        return {key: label.rpartition("(")[0] for key, label in DEMO_PLAYERS.items() if key not in used}
    rows = db.execute("SELECT a.id, a.name " + RAFFLE_POOL + " ORDER BY a.id")
    return {r["id"]: r["name"] for r in rows}


# The audio track locks the name at 3850, 4500 and 5150 ms.
RAFFLE_PICK_MS = 2650
RAFFLE_REVEAL_MS = 5150
RAFFLE_END_MS = 8200


def raffle_busy(session):
    return bool(session["rolling"] or (session["start_ms"] and
                time.time() * 1000 < session["start_ms"] + RAFFLE_END_MS))


def schedule_draw(demo, epoch, number, start_ms):
    delay = max(0, (start_ms + RAFFLE_PICK_MS) / 1000 - time.time())
    timer = threading.Timer(delay, draw_winner, args=(number, demo, epoch, "stop", start_ms))
    timer.daemon = True
    timer.start()


def draw_winner(expected_round, demo=False, epoch=None, operation="draw", start_ms=None):
    mode = "demo" if demo else "live"
    table = "demo_winners" if demo else "raffle_winners"
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        session = db.execute("SELECT * FROM raffle_sessions WHERE mode=?", (mode,)).fetchone()
        if epoch is not None and str(session["epoch"]) != epoch:
            return "already-drawn"
        next_round = db.execute(f"SELECT COALESCE(MAX(round), 0) + 1 FROM {table}").fetchone()[0]
        if expected_round != next_round:
            return "already-drawn"
        if operation == "auto" and raffle_busy(session):
            return "already-drawn"
        if start_ms is not None and start_ms != session["start_ms"]:
            return "already-drawn"
        if operation == "stop" and session["rolling"] != expected_round:
            return "already-drawn"
        candidates = raffle_candidates(db, demo)
        if not candidates:
            db.execute("UPDATE raffle_sessions SET rolling=0,start_ms=0 WHERE mode=?", (mode,))
            return "empty"
        if operation == "auto":
            # Give the controller and projector a short common lead-in.
            start = int(time.time() * 1000) + 1000
            db.execute("UPDATE raffle_sessions SET rolling=?,start_ms=? WHERE mode=?", (expected_round, start, mode))
            db.commit()
            schedule_draw(demo, str(session["epoch"]), expected_round, start)
            return "rolling"
        if operation == "start":
            db.execute("UPDATE raffle_sessions SET rolling=? WHERE mode=?", (expected_round, mode))
            return "rolling"
        db.execute("UPDATE raffle_sessions SET rolling=0, stopped_ms=? WHERE mode=?", (int(time.time()*1000), mode))
        winner = secrets.choice(list(candidates))
        db.execute(f"INSERT INTO {table}(round, person_id) VALUES (?, ?)", (next_round, winner))
    return "drawn"


RESETTABLE = {"pending", "unknown", "confirmed", "failed"}


def delivery_snapshot(row, stage):
    ticket = stage == "ticket"
    return signature(repr(("reset-one", stage, row["id"], row["ticket"], row["phone"],
                           row["status"] if ticket else row["delivery"],
                           row["reference"] if ticket else row["notice_reference"],
                           row["ticket_attempt_at"] if ticket else row["notice_code"])))


def reset_one_delivery(stage, person_id, snapshot):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if stage == "ticket":
            row = db.execute("SELECT * FROM applications WHERE id=?", (person_id,)).fetchone()
        elif stage in STAGES:
            row = db.execute("""SELECT a.*, n.status AS delivery, n.reference AS notice_reference,
                n.code AS notice_code FROM applications a JOIN notices n ON n.person_id=a.id
                WHERE a.id=? AND n.stage=?""", (person_id, stage)).fetchone()
        else:
            return False
        if not row or snapshot != delivery_snapshot(row, stage):
            return False
        if (row["status"] if stage == "ticket" else row["delivery"]) not in RESETTABLE:
            return False
        if stage == "ticket":
            db.execute("""UPDATE applications SET status='new', reference=NULL, code=NULL,
                confirmed_at=NULL, ticket_attempt_at=NULL, ticket_account=NULL WHERE id=?""", (person_id,))
        else:
            db.execute("DELETE FROM notices WHERE person_id=? AND stage=?", (person_id, stage))
        return True


def reset_snapshot(rows):
    history = sorted((r["id"], r["status"], r["ticket_attempt_at"], r["reference"])
                     for r in rows if r["status"] != "new")
    return signature("reset-ticket-history:" + repr(history))


def reset_ticket_history(snapshot):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT id, status, ticket_attempt_at, reference FROM applications").fetchall()
        if any(r["status"] in ("queued", "sending") for r in rows) or snapshot != reset_snapshot(rows):
            return None
        return db.execute("""UPDATE applications SET status='new', reference=NULL, code=NULL,
            confirmed_at=NULL, ticket_attempt_at=NULL, ticket_account=NULL WHERE status!='new'""").rowcount


def ticket_retry_wait_elapsed(row, now):
    attempt = row["ticket_attempt_at"]
    return attempt is None or now - attempt >= TICKET_RETRY_SECONDS


def ticket_can_send(row, now):
    if not row["phone"] or row["canceled_at"] or not provider_for(row["category"]):
        return False
    status = row["status"]
    if status == "new" or (status == "confirmed" and row["confirmation_token"] is None):
        return True
    can_check_result = status in ("pending", "unknown") and bool(row["reference"])
    return (status == "failed" or can_check_result) and ticket_retry_wait_elapsed(row, now)


def lookup_ticket_delivery(row):
    service = providers.get(row["ticket_account"] or "welfare", {}).get(False)
    if service is None:
        raise LookupError("Solapi account is unavailable")
    return service.status(row["reference"])


def mark_ticket_failed(application_id):
    with database() as db:
        row = db.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if (row is None or row["canceled_at"] or row["status"] not in ("pending", "unknown")
            or not ticket_retry_wait_elapsed(row, time.time())):
        return None
    status = "failed"
    code = "솔라피 콘솔에서 실패 확인"
    if row["reference"]:
        try:
            reported, reported_code = lookup_ticket_delivery(row)
            if reported in ("failed", "confirmed"):
                status = reported
                code = reported_code or code
        except Exception as error:
            logging.warning("Solapi reconciliation lookup failed (%s)", type(error).__name__)
    with database() as db:
        changed = db.execute("""
            UPDATE applications SET status = ?, code = ?,
                confirmed_at = CASE WHEN ? = 'confirmed' THEN CURRENT_TIMESTAMP ELSE confirmed_at END
            WHERE id = ? AND canceled_at IS NULL
              AND status = ? AND reference IS ? AND ticket_attempt_at IS ?
        """, (status, code, status, row["id"], row["status"], row["reference"], row["ticket_attempt_at"])).rowcount
    return status if changed else None


def queue_single_ticket(application_id, expected=None):
    with database() as db:
        row = db.execute("SELECT * FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None or not ticket_can_send(row, time.time()):
        return 0
    if expected is not None and expected != bulk_snapshot([row]):
        return 0
    if row["status"] in ("pending", "unknown") and row["reference"]:
        try:
            status, code = lookup_ticket_delivery(row)
        except Exception as error:
            logging.warning("Solapi retry status check failed (%s)", type(error).__name__)
            return 0
        if status == "confirmed":
            with database() as db:
                db.execute("""
                    UPDATE applications
                    SET status = 'confirmed', code = ?, confirmed_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status IN ('pending', 'unknown') AND reference = ?
                """, (code, row["id"], row["reference"]))
            return 0
        if status != "failed":
            return 0
    with database() as db:
        count = db.execute("""
            UPDATE applications SET status = 'queued'
            WHERE id = ? AND canceled_at IS NULL AND phone = ? AND category IS ?
              AND status = ? AND reference IS ? AND ticket_attempt_at IS ?
              AND id NOT IN (SELECT person_id FROM ticket_reservations WHERE state='waiting')
        """, (row["id"], row["phone"], row["category"], row["status"], row["reference"], row["ticket_attempt_at"])).rowcount
    if count:
        send_ready.set()
    return count


def bulk_snapshot(rows):
    recipients = sorted((row["id"], row["phone"], account_for(row["category"])) for row in rows)
    return signature("bulk:" + repr(recipients))


def queue_tickets(application_id=None, through_id=None, expected=None):
    if application_id is not None:
        return queue_single_ticket(application_id)
    categories = sendable_categories()
    if not categories:
        return 0
    placeholders = ", ".join("?" for _ in categories)
    with database() as db:
        if expected is not None:
            db.execute("BEGIN IMMEDIATE")
            ready = db.execute(f"""
                SELECT id, category, phone FROM applications WHERE status = 'new' AND canceled_at IS NULL AND phone != ''
                AND COALESCE(category, '') IN ({placeholders})
                AND id NOT IN (SELECT person_id FROM ticket_reservations WHERE state='waiting')
            """, categories).fetchall()
            if not hmac.compare_digest(expected.encode(), bulk_snapshot(ready).encode()):
                return None
        count = db.execute(f"""
            UPDATE applications SET status = 'queued'
            WHERE status = 'new' AND canceled_at IS NULL AND phone != ''
              AND id <= ? AND COALESCE(category, '') IN ({placeholders})
                AND id NOT IN (SELECT person_id FROM ticket_reservations WHERE state='waiting')
        """, (through_id, *categories)).rowcount
    if count:
        send_ready.set()
    return count


def ticket_fingerprint(row):
    account = account_for(row["category"])
    service = provider_for(row["category"])
    identity = (row["id"], row["ticket"], row["name"], row["phone"], row["category"],
                row["companion_id"], account, getattr(service, "template", None),
                getattr(service, "channel", None), getattr(service, "sender", None))
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def ticket_schedule_time(timestamp):
    return datetime.fromtimestamp(timestamp, KST).strftime("%Y-%m-%d %H:%M")


def ticket_round_rows(db):
    return db.execute("""SELECT a.*,
        (SELECT MAX(r.rowid) FROM ticket_reservations r WHERE r.person_id=a.id) AS last_round,
        (SELECT MIN(r.due) FROM ticket_reservations r WHERE r.person_id=a.id AND r.state='waiting') AS next_due
        FROM applications a ORDER BY a.id DESC""").fetchall()


def ticket_round_key(row):
    # Bind a repeat request to the displayed round. A second submit must not create another batch.
    return signature(repr((ticket_fingerprint(row), row["last_round"], row["next_due"],
                           row["status"] == "new", row["ticket_attempt_at"])))


def ticket_round_eligible(row):
    return (row["phone"] and not row["canceled_at"] and provider_for(row["category"])
            and row["status"] in ("new", "confirmed", "pending", "unknown", "failed"))


def save_ticket_reservation(day, clock, keys, *, repeat=False, immediate=False, from_form=False):
    wanted = set(keys)
    if not wanted or (not immediate and not day):
        raise ValueError("발송 날짜와 초대장을 받을 사람을 선택하세요.")
    batch = secrets.token_hex(12)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        created = int(time.time())
        due = created if immediate else schedule_time(day, clock)
        available = {}
        for row in ticket_round_rows(db):
            if not ticket_round_eligible(row):
                continue
            if not repeat and (row["status"] != "new" or row["next_due"] is not None):
                continue
            key = ticket_round_key(row) if from_form else ticket_fingerprint(row)
            if key in wanted:
                available[key] = row
        if wanted != available.keys():
            raise ValueError("발송 대상이나 예약이 변경됐습니다. 명단을 새로 확인하세요.")
        for row in available.values():
            if db.execute("""SELECT 1 FROM ticket_reservations WHERE person_id=?
                    AND state='waiting' AND abs(due-?) < ?""", (row["id"], due, TICKET_RETRY_SECONDS)).fetchone():
                raise ValueError("이미 같은 시간대에 예약한 사람이 있습니다. 1분 이상 간격을 두세요.")
            if row["ticket_attempt_at"] and due - row["ticket_attempt_at"] < TICKET_RETRY_SECONDS:
                raise ValueError("방금 발송한 사람이 있습니다. 마지막 발송에서 1분 후 다시 보내세요.")
        if repeat:
            # Adding an earlier round must not silently suppress a previously booked later round.
            db.executemany("""UPDATE ticket_reservations SET repeat_ok=1
                WHERE state='waiting' AND person_id=? AND due>?""",
                [(r["id"], due) for r in available.values()])
        db.executemany("""INSERT INTO ticket_reservations(batch,person_id,ticket,fingerprint,due,created,repeat_ok)
            VALUES(?,?,?,?,?,?,?)""", [(batch, r["id"], r["ticket"], ticket_fingerprint(r), due, created, repeat)
                                       for r in available.values()])
    send_ready.set()
    return batch


def cancel_ticket_reservation(batch, target):
    if target != "all" and not re.fullmatch(r"[0-9]{1,18}", target):
        raise ValueError("취소 대상을 확인하세요.")
    with database() as db:
        count = db.execute("""UPDATE ticket_reservations SET state='canceled',changed=unixepoch()
            WHERE batch=? AND state='waiting' AND (?='all' OR person_id=?)""",
            (batch, target, target)).rowcount
        if not count:
            raise ValueError("이미 처리되었거나 취소된 예약입니다. 발송 상태를 확인하세요.")
    return count


def claim_reserved_ticket():
    # Claim one recipient at a time so the rest of the batch can still be canceled.
    query = """SELECT r.* FROM ticket_reservations r
               LEFT JOIN applications a ON a.id=r.person_id
               WHERE r.state='waiting' AND r.due<=?1
                 AND (a.ticket_attempt_at IS NULL OR a.ticket_attempt_at<=?1-?2)
               ORDER BY r.due,r.person_id LIMIT 1"""
    with database() as db:
        if not db.execute(query, (time.time(), TICKET_RETRY_SECONDS)).fetchone():
            return None
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        while job := db.execute(query, (now, TICKET_RETRY_SECONDS)).fetchone():
            row = db.execute("SELECT * FROM applications WHERE id=? AND ticket=?",
                             (job["person_id"], job["ticket"])).fetchone()
            reason = ""
            if datetime.fromtimestamp(job["due"], KST).date() != datetime.fromtimestamp(now, KST).date():
                reason = "예약일 종료"
            elif not row or row["canceled_at"] or not row["phone"] or row["status"] in ("queued", "sending"):
                reason = "참가 상태 변경 또는 발송 진행 중"
            elif not job["repeat_ok"] and row["status"] != "new":
                reason = "이미 발송함"
            elif not provider_for(row["category"]) or ticket_fingerprint(row) != job["fingerprint"]:
                reason = "발송 계정·템플릿 또는 대상 변경"
            db.execute("""UPDATE ticket_reservations SET state=?,reason=?,changed=?
                          WHERE batch=? AND person_id=?""",
                       ("excluded" if reason else "sending", reason or None, now, job["batch"], job["person_id"]))
            if not reason:
                # Stop the preceding pending record from inheriting the result of this new request.
                db.execute("""UPDATE ticket_reservations SET state='unresolved', changed=?
                    WHERE person_id=? AND state IN ('pending','unknown')""", (now, row["id"]))
                return db.execute("""UPDATE applications SET status='sending',reference=NULL,code=NULL,confirmed_at=NULL,
                    ticket_attempt_at=?, confirmation_token=COALESCE(confirmation_token,?),ticket_account=?
                    WHERE id=? RETURNING *""", (now, secrets.token_urlsafe(32), account_for(row["category"]),
                                               row["id"])).fetchone()
    return None


def issue_next_ticket(arrival=False):
    row = None if arrival else claim_reserved_ticket()
    if row is None:
        row = claim_immediate_ticket(arrival)
    if row is None:
        return False
    prefix = "arrival_" if arrival else ""
    account_column = "arrival_account" if arrival else "ticket_account"

    service = providers[row[account_column]][arrival]
    try:
        status, reference, code = service.send(row)
    except Exception as error:
        logging.warning("Solapi send outcome unknown (%s)", type(error).__name__)
        status, reference, code = "unknown", None, None
    with database() as db:
        db.execute(f"""
            UPDATE applications SET {prefix}status = ?, {prefix}reference = ?, {prefix}code = ?
            WHERE id = ? AND {prefix}status = 'sending'
        """, (status, reference, code, row["id"]))
    return True


def claim_immediate_ticket(arrival):
    categories = sendable_categories(arrival)
    if not categories:
        return None
    placeholders = ", ".join("?" for _ in categories)
    prefix = "arrival_" if arrival else ""
    account_column = "arrival_account" if arrival else "ticket_account"
    attempt = "" if arrival else "ticket_attempt_at = unixepoch(),"
    with database() as db:
        row = db.execute(f"""
            UPDATE applications
            SET {prefix}status = 'sending', {prefix}reference = NULL, {prefix}code = NULL, {attempt}
                confirmation_token = COALESCE(confirmation_token, ?),
                {account_column} = CASE WHEN ? AND instr(category, ?) > 0 THEN 'activity' ELSE 'welfare' END
            WHERE id = (
                SELECT id FROM applications
                WHERE {prefix}status = 'queued' AND canceled_at IS NULL AND phone != '' AND COALESCE(category, '') IN ({placeholders})
                ORDER BY id LIMIT 1
            )
            RETURNING *
        """, (secrets.token_urlsafe(32), separate_activity, activity_category, *categories)).fetchone()
    return row


def notice_rows(db, stage):
    return db.execute("""SELECT a.*, g.name AS guest, g.canceled_at AS guest_canceled,
        n.status AS delivery, n.expires_at AS notice_expiry, n.reference AS notice_reference, n.code AS notice_code FROM applications a
        LEFT JOIN applications g ON g.id=a.companion_id AND g.category='복지관 이용인'
        LEFT JOIN notices n ON n.person_id=a.id AND n.stage=?
        ORDER BY a.name, a.phone""", (stage,)).fetchall()


def notice_variant(stage, companion):
    return stage + ("_paired" if companion else "_solo")


def selected_notice_variant(row, stage):
    common = stage + "_common"
    if stage == "receipt" and row["companion_id"] is not None:
        specific = notice_variant(stage, row["companion_id"])
        if provider_for(row["category"], specific):
            return specific
    if row["companion_id"] is None or provider_for(row["category"], common):
        return common
    return notice_variant(stage, row["companion_id"])


def notice_problem(row, stage, variant=None):
    if not row["phone"]:
        return "전화번호 없음 · 발송 제외"
    if row["canceled_at"]:
        return "참여 취소"
    if account_for(row["category"]) is None:
        return "비용 부담 계정을 위한 구분 등록 필요"
    account = account_for(row["category"])
    variant = variant or selected_notice_variant(row, stage)
    if not providers.get(account) and not provider_for(row["category"], variant):
        prefix = template_prefix(account)
        if not all(solapi_credentials(prefix)):
            return f"{account_labels[account]} 솔라피 인증 설정 필요"
        if account == "activity" and solapi_credentials(prefix)[0] == solapi_credentials("SOLAPI_")[0]:
            return "활동지원사 전용 API 키 확인 필요"
    if not any(provider_for(row["category"], stage + "_" + mode) for mode in ("common", "solo", "paired")):
        return f"{account_labels[account]} {STAGES[stage]} 템플릿 미설정"
    if variant.endswith("_common"):
        return "" if provider_for(row["category"], variant) else f"{account_labels[account_for(row['category'])]} 공통 {STAGES[stage]} 설정 또는 참석 형태 지정 필요"
    companion = row["companion_id"]
    if companion is None:
        return "참석 형태 미지정"
    if companion > 0 and (not row["guest"] or row["guest_canceled"]):
        return "동반 이용인 확인 필요"
    if not provider_for(row["category"], variant):
        mode = "동반" if companion else "단독"
        return f"{account_labels[account]} {STAGES[stage]} {mode} 템플릿 미설정"
    return ""


def notice_template_id(row, stage):
    service = provider_for(row["category"], selected_notice_variant(row, stage))
    return str(getattr(service, "template", ""))


def notice_snapshot(stage, rows):
    return signature(repr((stage, [
        (r["id"], r["phone"], r["companion_id"], account_for(r["category"]),
         selected_notice_variant(r, stage), notice_template_id(r, stage)) for r in rows])))


def queue_notices(stage, expected, person_id):
    with template_lock, database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = [r for r in notice_rows(db, stage) if not notice_problem(r, stage)
                and ((not person_id and not r["delivery"]) or
                     (str(r["id"]) == person_id and r["delivery"] in (None, "failed")))]
        if expected != notice_snapshot(stage, rows):
            return None
        enqueue_notices(db, stage, rows)
    send_ready.set()
    return len(rows)


def enqueue_notices(db, stage, rows, expires_at=None):
    db.executemany("""INSERT INTO notices(person_id,stage,companion_id,account,status,expires_at,variant,template_id)
            VALUES(?,?,?,?,'queued',?,?,?) ON CONFLICT(person_id,stage) DO UPDATE SET
            status='queued', expires_at=excluded.expires_at, variant=excluded.variant, template_id=excluded.template_id, companion_id=excluded.companion_id, account=excluded.account, reference=NULL, code=NULL
            WHERE notices.status='failed'""",
            [(r["id"], stage, r["companion_id"] or 0, account_for(r["category"]), expires_at, selected_notice_variant(r, stage), notice_template_id(r, stage)) for r in rows])


REMINDER_DAY = CHECK_IN_OPENS_AT.replace(hour=0) - timedelta(days=1)
REMINDER_END = int((REMINDER_DAY + timedelta(days=1)).timestamp())


def schedule_time(day, clock):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
        raise ValueError("발송할 시와 분을 선택하세요.")
    hour, minute = map(int, clock.split(":"))
    if day is None:
        day = REMINDER_DAY.date().isoformat()
    try:
        date = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise ValueError("발송 날짜를 선택해 주세요.") from None
    if date.year >= 9999:
        raise ValueError("발송 연도를 확인해 주세요.")
    due = int(date.replace(hour=hour, minute=minute, tzinfo=KST).timestamp())
    if due <= time.time():
        raise ValueError("이미 지난 시각입니다. 미래 시각을 선택하세요.")
    return due


def reminder_time(day, clock):
    due = schedule_time(day, clock)
    if not any(provider_for(category, "reminder_" + mode) for category in CATEGORIES for mode in ("common", "solo", "paired")):
        raise ValueError("전날 안내 템플릿을 먼저 연결해 주세요.")
    return due


def recipient_key(row):
    # Stable across restarts. Never redirect a reservation to a replacement participant.
    identity = (row["id"], row["ticket"], row["phone"], row["companion_id"],
                account_for(row["category"]), selected_notice_variant(row, "reminder"),
                notice_template_id(row, "reminder"))
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def reminder_identity(row):
    # Keep a stable lookup across phone/template edits without retaining contact details.
    return hashlib.sha256(row["ticket"].encode()).hexdigest()


def reminder_exclusion(row, key):
    if row is None:
        return "명단 삭제 또는 예약 정보 불일치"
    if row["delivery"]:
        return "기존 발송 기록 · " + labels[row["delivery"]]
    problem = notice_problem(row, "reminder")
    if problem:
        return problem
    if recipient_key(row) != key:
        return "전화번호·동반 정보·발송 계정 또는 템플릿 변경"
    return ""


def save_selected_reminder(day, clock, recipients):
    targets = set(recipients)
    if not targets:
        raise ValueError("예약할 사람을 한 명 이상 선택하세요.")
    with template_lock, database() as db:
        db.execute("BEGIN IMMEDIATE")
        due = reminder_time(day, clock)
        available = {recipient_key(r): reminder_identity(r) for r in notice_rows(db, "reminder")
                     if not r["delivery"] and not notice_problem(r, "reminder")}
        if not targets <= available.keys():
            raise ValueError("선택한 사람의 정보나 발송 상태가 변경되었습니다. 다시 선택해 주세요.")
        for row in db.execute("SELECT recipients FROM selected_reminders WHERE state='waiting'"):
            if targets.intersection(json.loads(row["recipients"])):
                raise ValueError("이미 선택 예약 중인 사람이 있습니다. 예약 목록을 확인하세요.")
        audit = {key: {"person": available[key]} for key in targets}
        db.execute("INSERT INTO selected_reminders(version,due,recipients,audit) VALUES(?,?,?,?)",
                   (secrets.token_hex(12), due, json.dumps(sorted(targets)), json.dumps(audit)))
    send_ready.set()


def cancel_selected_reminder(version):
    with database() as db:
        if not db.execute("DELETE FROM selected_reminders WHERE version=? AND state='waiting'", (version,)).rowcount:
            raise ValueError("이미 취소되었거나 처리된 선택 예약입니다.")


def change_reminder_schedule(clock, version, cancel=False, *, day=None):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM reminder_schedule WHERE id=1").fetchone()
        if version != (current["version"] if current else ""):
            raise ValueError("예약 상태가 변경되었습니다. 현재 예약을 확인하세요.")
        if cancel:
            if not current or current["state"] != "waiting":
                raise ValueError("이미 처리된 예약입니다.")
            db.execute("UPDATE reminder_schedule SET state='canceled', version=? WHERE id=1",
                       (secrets.token_hex(12),))
            return
        due = reminder_time(day, clock)
        db.execute("""INSERT OR REPLACE INTO reminder_schedule(id,due,state,version,scope) VALUES(1,?,'waiting',?,'all')""",
                   (due, secrets.token_hex(12)))
    send_ready.set()


def ticket_booking_panel(ready, waiting):
    options = "".join(f"""<label class="check"><input type="checkbox" name="recipient"
        data-repeat="{int(row['status'] != 'new' or row['next_due'] is not None)}"
        value="{ticket_round_key(row)}"><strong>{escape(row['name'])}</strong>
        {escape(row['phone'])} · {escape(row['category'] or '미분류')} · {labels[row['status']]}
        {(' · 예약 ' + ticket_schedule_time(row['next_due'])) if row['next_due'] else ''}</label>"""
        for row in sorted(ready, key=lambda r: (r["name"], r["phone"])))
    today = datetime.now(KST).date()
    return f"""<section class="participant-edit selected-reminder ticket-booking">
      <div class="booking-heading"><h2>참가권 발송 · 재발송</h2>
        <a href="/admin/messages?stage=ticket-log" id="live-ticket-count" data-live>예약 로그 · 대기 {len(waiting)}명 →</a></div>
      <details id="book-tickets"><summary>전체·선택 발송 및 예약</summary>
        <form id="selected-reminder" method="post" action="/admin/schedule-ticket">
          <input type="hidden" name="csrf" value="{csrf}">
          <label class="check"><input type="checkbox" id="include-sent" name="repeat" value="yes">
            기존 발송·예약자 포함</label>
          <p>같은 개인 참가권을 다시 보냅니다. 기존 예약도 유지됩니다. 두 번 예약하려면 시각을 1분 이상 띄워 주세요.</p>
          <div class="fields"><label>발송 날짜<input name="day" type="date" min="{today}" value="{today}" required></label>
          <label>발송 시각 (한국시간)<input name="clock" type="time" required></label></div>
          <input type="search" placeholder="이름, 전화번호, 소속 검색" aria-label="초대장 예약 대상 검색">
          <label class="check"><input type="checkbox" id="pick-visible">현재 보이는 사람 전체 선택</label>
          <div class="recipient-list" id="live-recipients" data-live>{options or '발송 가능한 참가자가 없습니다.'}</div>
          <p id="ticket-empty" hidden>표시할 사람이 없습니다. 기존 발송·예약자 포함 또는 검색어를 확인하세요.</p>
          <output aria-live="polite">선택 0명</output>
          <label class="check"><input type="checkbox" name="confirm" value="yes" required>
          대상과 시간을 확인했습니다. 실제 알림톡 발송 비용이 발생합니다.</label>
          <button name="action" value="save">선택한 사람에게 예약 발송</button>
          <button name="action" value="now" class="button-quiet" formnovalidate>선택한 사람에게 지금 발송</button>
        </form>
      </details></section>"""


def ticket_cancel_control(batch, target, title):
    return f"""<details class="schedule-cancel" id="cancel-{batch}-{target}">
        <summary>{title}</summary><form method="post" action="/admin/schedule-ticket">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="batch" value="{batch}">
        <input type="hidden" name="target" value="{target}">
        <button name="action" value="cancel">{title} 확정</button></form></details>"""


def ticket_log():
    with database() as db:
        records = db.execute("""SELECT r.*, a.id,a.name,a.phone,a.category,a.companion_id
            FROM ticket_reservations r LEFT JOIN applications a
              ON a.id=r.person_id AND a.ticket=r.ticket
            ORDER BY r.due DESC,r.created DESC,a.name,a.phone""").fetchall()
    batches = {}
    for item in records:
        batches.setdefault(item["batch"], []).append(item)
    cards = []
    now = time.time()
    waiting_people = {r["person_id"] for r in records if r["state"] == "waiting"}
    waiting_total = 0
    for batch, group in batches.items():
        first = group[0]
        pending = sum(item["state"] == "waiting" for item in group)
        waiting_total += pending
        counts = Counter()
        lines = []
        for item in group:
            state = item["state"]
            status = {"waiting": "발송 준비", "canceled": "예약 취소", "excluded": "발송 제외",
                      "unresolved": "결과 미확인 · 발송 기록 변경"}.get(state, labels.get(state, state))
            cancel = ""
            if state == "waiting":
                cancel = ticket_cancel_control(batch, item["person_id"], "개별 취소")
                if not item["id"] or not provider_for(item["category"]) or ticket_fingerprint(item) != item["fingerprint"]:
                    status = "제외 예정 · 발송 설정 변경"
                elif item["due"] <= now:
                    status = "예약 시각 도래 · 순서 대기"
            counts[status] += 1
            person = f"{item['name']} ({item['phone'][-4:] or '번호 없음'})" if item["name"] else "삭제된 참가자"
            info = " · ".join(filter(None, [item["reason"], ticket_schedule_time(item["changed"]) if item["changed"] else ""]))
            lines.append(f"""<li><div><b>{escape(person)}</b> · {escape(status)}
                <small>{escape(info)}</small></div>{cancel}</li>""")
        summary = " · ".join(f"{escape(k)} {n}명" for k, n in counts.items())
        cancel_all = ticket_cancel_control(batch, "all", f"이 예약의 남은 {pending}명 취소") if pending else ""
        card = f"""<section class="participant-edit">
            <h2>{"즉시 발송" if first["due"] == first["created"] else "예약 시각"} · {ticket_schedule_time(first['due'])}</h2>
            <small>등록 {ticket_schedule_time(first['created'])} · 총 {len(group)}명 · {"재발송 포함" if first["repeat_ok"] else "미발송자만"}</small>
            <strong>{summary}</strong>
            <details class="reminder-history" id="batch-{batch}">
              <summary>명단 보기 · 개별 취소</summary><ul>{''.join(lines)}</ul>
            </details>{cancel_all}</section>"""
        cards.append(((0, first["due"]) if pending else (1, -first["due"]), card))
    health = "발송 작업 실행 중" if sender and sender.is_alive() else "발송 작업 중지 · 서버와 솔라피 설정을 확인하세요"
    history = "".join(card for _, card in sorted(cards)) or "<p>초대장 예약 내역이 없습니다.</p>"
    return f"""<div id="live-ticket-log" data-live class="schedule-board ticket-log">
      <div class="participant-edit">
        <h2>초대장 예약 대기 {len(waiting_people)}명 · {waiting_total}건</h2>
        <strong>{health}</strong>
        <p>한국시간 기준으로 자동 갱신됩니다. 발송 요청 전까지 취소할 수 있습니다.
        취소는 선택한 회차에만 적용됩니다.</p>
        <p id="log-match-count" hidden></p>
        <a href="/admin/messages#book-tickets">초대장 예약 등록 →</a>
      </div>{history}</div>"""


def schedule_cancel_form(version, selected, due):
    label, action = ("선택 예약", "cancel-selected") if selected else ("전체 예약", "cancel")
    warning = ("같은 사람이 전체 예약에 포함되면 발송될 수 있습니다." if selected
               else "별도로 등록한 선택 예약은 그대로 유지됩니다.")
    return f"""<details class="schedule-cancel" id="cancel-{version}">
        <summary>{label} 취소</summary>
        <form action="/admin/schedule-reminder" method="post">
          <input type="hidden" name="csrf" value="{csrf}">
          <input type="hidden" name="version" value="{version}">
          <p>{due} {label}을 취소할까요? {warning}</p>
          <button name="action" value="{action}">{label} 취소 확정</button>
        </form></details>"""


def schedule_storage():
    mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    path = DB.resolve()
    if mount and path.is_relative_to(Path(mount).resolve()):
        return "Railway 볼륨 경로에 저장 중"
    if path.parent.is_mount() and path.parent != Path("/"):
        return "마운트된 경로에 저장 중 · 같은 볼륨을 유지하세요"
    return "영구 저장 여부 미확인 · 재배포 전 Railway 볼륨 연결을 확인하세요"


def all_reminder_reason(row, scope):
    if scope != "all" and activity_category not in (row["category"] or "").split(" / "):
        return "기존 활동지원사 예약 대상 아님"
    if row["delivery"]:
        return "기존 발송 기록 · " + labels[row["delivery"]]
    return notice_problem(row, "reminder")


def all_reminder_summary(schedule, rows, jobs):
    if not schedule:
        return "<strong>전체 예약 없음</strong>"
    due = datetime.fromtimestamp(schedule["due"], KST).strftime("%Y-%m-%d %H:%M")
    title = "전체 예약" if schedule["scope"] == "all" else "기존 활동지원사 예약"
    state = schedule["state"]
    if state != "waiting":
        status = {"processed": f"대기열 등록 {schedule['queued']}명 · 수신 여부는 전날 안내 명단에서 확인하세요.",
                  "canceled": "취소 완료", "expired": "기한 종료 · 미발송"}.get(state, "상태 확인 필요")
        return f"<strong>{title} · {due}</strong><p>{status}</p>"
    earlier = {key for job in jobs if job["state"] == "waiting" and job["due"] <= schedule["due"]
               for key in json.loads(job["recipients"])}
    included, excluded = [], []
    for row in rows:
        reason = all_reminder_reason(row, schedule["scope"])
        if not reason and recipient_key(row) in earlier:
            reason = "같은 시각 또는 앞선 선택 예약 우선"
        name = escape(f"{row['name']} ({row['phone'][-4:] or '번호 없음'})")
        if reason:
            excluded.append(f"<li>{name} · {escape(reason)}</li>")
        else:
            included.append(f"<li>{name}</li>")
    status = "예약 대기 중" if schedule["due"] > time.time() else "예약 시각 경과 · 대기열 미등록"
    count = f"현재 예상 {len(included)}명" if included else "현재 예상 0명 · 제외 사유를 확인하세요"
    return f"""<strong>{title} · {status}</strong><h2>{due}</h2>
        <b>{count}</b>
        <p>예약 시각에 명단을 다시 확인합니다. 먼저 발송된 사람은 제외됩니다.</p>
        <details class="reminder-history" id="forecast-{schedule['version']}">
          <summary>대상 {len(included)}명 · 제외 {len(excluded)}명 확인</summary>
          <ul>{''.join(included + excluded) or '<li>등록된 참가자가 없습니다.</li>'}</ul>
        </details>{schedule_cancel_form(schedule['version'], False, due)}"""


def reminder_jobs(db):
    return db.execute("""SELECT * FROM selected_reminders WHERE state='waiting'
        OR version IN (SELECT version FROM selected_reminders WHERE state!='waiting'
                       ORDER BY due DESC LIMIT 10)
        ORDER BY state='waiting' DESC, due""").fetchall()


def process_due_reminder():
    with template_lock, database() as db:
        now = time.time()
        due_query = """SELECT due,version,recipients,audit,'selected' AS scope FROM selected_reminders
                       WHERE state='waiting' AND due<=?
                       UNION ALL SELECT due,version,NULL,NULL,scope FROM reminder_schedule
                       WHERE state='waiting' AND due<=? ORDER BY due, recipients DESC"""
        if not db.execute(due_query, (now, now)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        for schedule in db.execute(due_query, (now, now)).fetchall():
            scheduled = datetime.fromtimestamp(schedule["due"], KST)
            expires = int((scheduled.replace(hour=0, minute=0, second=0) + timedelta(days=1)).timestamp())
            selected = schedule["scope"] == "selected"
            rows = []
            if selected:
                audit = json.loads(schedule["audit"] or "{}")
                people = notice_rows(db, "reminder")
                by_key = {recipient_key(r): r for r in people}
                by_person = {reminder_identity(r): r for r in people}
                for key in dict.fromkeys(json.loads(schedule["recipients"])):
                    entry = audit.setdefault(key, {})
                    row = by_key.get(key) or by_person.get(entry.get("person"))
                    reason = reminder_exclusion(row, key) if now < expires else "예약 기한 종료"
                    entry["reason"] = reason
                    if not reason:
                        rows.append(row)
            elif now < expires:
                rows = [r for r in notice_rows(db, "reminder")
                        if not all_reminder_reason(r, schedule["scope"])]
            if rows:
                enqueue_notices(db, "reminder", rows, expires)
            state = "processed" if now < expires else "expired"
            if selected:
                db.execute("UPDATE selected_reminders SET state=?,queued=?,audit=? WHERE version=?",
                           (state, len(rows), json.dumps(audit), schedule["version"]))
            else:
                db.execute("UPDATE reminder_schedule SET state=?,queued=?,version=? WHERE id=1",
                           (state, len(rows), secrets.token_hex(12)))


def issue_notice():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("""SELECT n.*, a.category,a.canceled_at,a.companion_id AS current_guest,a.phone,a.name,
            g.name AS guest, g.canceled_at AS guest_canceled FROM notices n JOIN applications a ON a.id=n.person_id
            LEFT JOIN applications g ON g.id=a.companion_id AND g.category='복지관 이용인'
            WHERE n.status='queued' ORDER BY n.rowid LIMIT 1""").fetchone()
        if not job:
            return False
        key = (job["person_id"], job["stage"])
        variant = job["variant"] or notice_variant(job["stage"], job["companion_id"])
        problem = notice_problem(job, job["stage"], variant)
        if job["expires_at"] and time.time() >= job["expires_at"]:
            problem = "전날 안내 예약 기한 종료"
        changed_type = not variant.endswith("_common") and job["current_guest"] != job["companion_id"]
        service = providers.get(job["account"], {}).get(variant)
        if service and job["template_id"] and job["template_id"] != str(getattr(service, "template", "")):
            problem = "템플릿 변경 · 다시 확인 필요"
        if not service and not problem:
            problem = "템플릿 설정 필요"
        if problem or changed_type or account_for(job["category"]) != job["account"]:
            db.execute("UPDATE notices SET status='failed',code=? WHERE person_id=? AND stage=?",
                       (problem or "대상 정보 변경", *key))
            return True
        path = ticket_path(db, job["person_id"])
        db.execute("UPDATE notices SET status='sending' WHERE person_id=? AND stage=?", key)
    try:
        result = service.send_alimtalk(job["phone"], {"#{이름}": job["name"], "#{참가토큰}": path.rsplit("/", 1)[1]})
    except Exception as error:
        logging.warning("Notice outcome unknown (%s)", type(error).__name__)
        result = ("unknown", None, "")
    with database() as db:
        db.execute("UPDATE notices SET status=?, reference=?, code=? WHERE person_id=? AND stage=? AND status='sending'",
                   (*result, *key))
    return True


def refresh_notices():
    with database() as db:
        pending = db.execute("SELECT * FROM notices WHERE status='pending'").fetchall()
    for job in pending:
        service = providers.get(job["account"], {}).get(job["variant"] or notice_variant(job["stage"], job["companion_id"]))
        if not service:
            continue
        try:
            status, code = service.status(job["reference"])
        except Exception as error:
            logging.warning("Notice lookup failed (%s)", type(error).__name__)
            continue
        if status:
            with database() as db:
                db.execute("""UPDATE notices SET status=?,code=? WHERE person_id=? AND stage=?
                    AND status='pending' AND reference=?""", (status, code, job["person_id"], job["stage"], job["reference"]))


def send_tickets(stop):
    while not stop.is_set():
        try:
            process_due_reminder()
            if issue_next_ticket(arrival=True) or issue_next_ticket() or issue_notice():
                stop.wait(0.5)
                continue
        except sqlite3.Error:
            logging.exception("Could not process the message queue")
        send_ready.wait(5)
        send_ready.clear()


def refresh_results():
    refresh_notices()
    for arrival, prefix, account_column in (
        (False, "", "ticket_account"), (True, "arrival_", "arrival_account")
    ):
        with database() as db:
            pending = db.execute(f"""
                SELECT id, {prefix}reference AS reference, COALESCE({account_column}, 'welfare') AS account
                FROM applications WHERE {prefix}status = 'pending'
            """).fetchall()
        for row in pending:
            service = providers.get(row["account"], {}).get(arrival)
            if service is None:
                continue
            try:
                status, code = service.status(row["reference"])
            except Exception as error:
                logging.warning("Solapi status check failed (%s)", type(error).__name__)
                continue
            if status:
                with database() as db:
                    db.execute(f"""
                        UPDATE applications
                        SET {prefix}status = ?, {prefix}code = ?,
                            confirmed_at = CASE WHEN ? AND ? = 'confirmed' THEN CURRENT_TIMESTAMP ELSE confirmed_at END
                        WHERE id = ? AND {prefix}status = 'pending' AND {prefix}reference = ?
                    """, (status, code, not prefix, status, row["id"], row["reference"]))


def ticket_path(db, person_id):
    row = db.execute("""
        UPDATE applications SET confirmation_token = COALESCE(confirmation_token, ?)
        WHERE id = ? RETURNING confirmation_token
    """, (secrets.token_urlsafe(32), person_id)).fetchone()
    return f"/confirm/{row['confirmation_token']}" if row else None


def ticket_checkin_open(now):
    event_midnight = CHECK_IN_OPENS_AT.replace(hour=0)
    return CHECK_IN_TEST_START <= now < event_midnight or now >= CHECK_IN_OPENS_AT


def needs_staff_confirmation(now):
    return CHECK_IN_OPENS_AT <= now < CHECK_IN_OPENS_AT + timedelta(hours=1)


def staff_prompt(path, person, proof_key, guest_id=""):
    guest_field = f'<input type="hidden" name="guest" value="{guest_id}">' if guest_id else ""
    return f"""<div class="staff-prompt">
        <strong>현장 담당자 확인</strong>
        <h2>{"동반 이용인 " if guest_id else ""}{escape(person["name"])}님의 참여를 확인할까요?</h2>
        <p>현장 접수 후 담당 선생님이 누르는 버튼입니다.</p>
        <p>아직 담당 선생님께 이 화면을 보여드리지 않았다면 <strong>‘취소’</strong>를 눌러 주세요.</p>
        <form method="post" action="{path}">
          {guest_field}
          <input type="hidden" name="proof" value="{signature(proof_key + ':staff')}">
          <a class="button-quiet" href="{path}#personal-ticket" autofocus>취소</a>
          <button name="step" value="staff-arrive">담당자 확인 완료</button>
        </form></div>"""


CHECKIN_LABELS = {"arrive": "접수 완료", "cancel-arrival": "참여 확인 취소",
                  "withdraw": "참여 취소", "restore-participation": "참여 복원"}


def record_on_site(action, application_id, *, companion_ticket=None, expected=None, source="관리자"):
    with database() as db:
        if companion_ticket or action in ("arrive", "send-arrival"):
            db.execute("BEGIN IMMEDIATE")
        if companion_ticket:
            linked = db.execute("""SELECT 1 FROM applications owner JOIN applications guest ON guest.id=owner.companion_id
                WHERE owner.confirmation_token=? AND guest.id=? AND owner.canceled_at IS NULL
                AND guest.category='복지관 이용인' AND guest.canceled_at IS NULL""", (companion_ticket, application_id)).fetchone()
            if not linked:
                return False
        if action in ("arrive", "send-arrival"):
            person = db.execute("SELECT id, category, phone FROM applications WHERE id = ?", (application_id,)).fetchone()
            if person is None:
                return False
            if expected is not None and expected != bulk_snapshot([person]):
                return False
            can_send_arrival = bool(person["phone"]) and provider_for(person["category"], arrival=True) is not None
        if action == "arrive":
            changed = db.execute("""
                UPDATE applications SET
                    arrived_at = CURRENT_TIMESTAMP,
                    completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP),
                    arrival_status = CASE WHEN arrival_status = 'new' AND ? THEN 'queued' ELSE arrival_status END
                WHERE id = ? AND canceled_at IS NULL AND arrived_at IS NULL
            """, (can_send_arrival, application_id)).rowcount
        elif action == "meal":
            changed = db.execute("""
                UPDATE applications SET meal_at = CURRENT_TIMESTAMP
                WHERE id = ? AND canceled_at IS NULL AND arrived_at IS NOT NULL AND meal_at IS NULL AND meal_eligible = 1
            """, (application_id,)).rowcount
        elif action == "withdraw":
            changed = db.execute("""
                UPDATE applications SET canceled_at = CURRENT_TIMESTAMP,
                    status = CASE
                        WHEN status != 'queued' THEN status
                        WHEN ticket_attempt_at IS NULL THEN 'new'
                        ELSE 'unknown'
                    END,
                    arrival_status = CASE WHEN arrival_status = 'queued' THEN 'new' ELSE arrival_status END
                WHERE id = ? AND canceled_at IS NULL
            """, (application_id,)).rowcount
        elif action == "restore-participation":
            changed = db.execute("""
                UPDATE applications SET canceled_at = NULL
                WHERE id = ? AND canceled_at IS NOT NULL
            """, (application_id,)).rowcount
        elif action == "cancel-meal":
            changed = db.execute("""
                UPDATE applications SET meal_at = NULL
                WHERE id = ? AND meal_at IS NOT NULL
            """, (application_id,)).rowcount
        elif action == "cancel-arrival":
            changed = db.execute("""
                UPDATE applications SET arrived_at = NULL, completed_at = NULL,
                    arrival_status = CASE WHEN arrival_status = 'queued' THEN 'new' ELSE arrival_status END
                WHERE id = ? AND arrived_at IS NOT NULL AND meal_at IS NULL
            """, (application_id,)).rowcount
        else:
            if not can_send_arrival:
                return False
            changed = db.execute("""
                UPDATE applications SET arrival_status = 'queued'
                WHERE id = ? AND canceled_at IS NULL AND arrived_at IS NOT NULL AND arrival_status IN ('new', 'failed')
            """, (application_id,)).rowcount
        if changed and action in CHECKIN_LABELS:
            db.execute("INSERT INTO checkin_events(person_id,action,source) VALUES(?,?,?)",
                       (application_id, action, source))
    if changed and action in ("arrive", "send-arrival"):
        send_ready.set()
    return bool(changed)


def poll_results(stop):
    while not stop.is_set():
        try:
            refresh_results()
        except sqlite3.Error:
            logging.exception("Could not refresh delivery statuses")
        stop.wait(15)


def participant_version(row):
    return signature(repr(tuple(row[key] for key in ("id", "phone", "category", "meal_eligible", "companion_id"))))


def signature(value):
    return hmac.digest(session_key, value.encode(), "sha256").hex()


def kst(value):
    if not value:
        return "—"
    utc = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    return utc.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def participant_option_fields(category="", meal=""):
    selected = category.split(" / ")
    category_options = "".join(
        f'<label><input type="checkbox" name="category" value="{value}"{" checked" if value in selected else ""}>{value}</label>'
        for value in CATEGORIES
    )
    meal_options = '<option value="">대상 여부 선택</option>' + "".join(
        f'<option value="{value}"{" selected" if value == meal else ""}>{value}</option>'
        for value in MEAL_OPTIONS
    )
    return f"""<div class="fields">
      <fieldset class="affiliations"><legend>소속 구분</legend>{category_options}
        <small>지원사·지원인 세 소속은 중복 선택 가능합니다.</small></fieldset>
      <div class="select-field"><label for="participant-meal">도시락 수령 대상</label>
        <select id="participant-meal" name="meal_eligible" required>{meal_options}</select></div>
    </div>"""


class App(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        path = urlsplit(self.path).path
        if path.startswith(("/confirm/", "/arrival/")):
            path = "/" + path.split("/")[1] + "/[redacted]"
        self.log_message("%s %s %s", self.command, path, code)

    def render(self, title, content, status=200, layout="login", invitation=False):
        event = "행복지킴이의 밤"
        mark = '<span class="brand-mark" aria-hidden="true">✦</span>'
        if layout == "dashboard":
            in_messages = urlsplit(self.path).path in ("/admin/messages", "/admin/test-alimtalk", "/admin/send-all")
            in_raffle = urlsplit(self.path).path == "/admin/raffle"
            raffle_current = ' aria-current="page"' if in_raffle else ''
            in_checkins = urlsplit(self.path).path == "/admin/checkins"
            roster_current = '' if in_messages or in_raffle or in_checkins else ' aria-current="page"'
            messages_current = ' aria-current="page"' if in_messages else ''
            frame = f"""
                <header class="topbar"><div class="topbar-inner">
                  <a class="brand" href="/admin">{mark}<span>{event}<small>남양주시장애인복지관</small></span></a>
                  <form action="/admin/logout" method="post">
                    <input type="hidden" name="csrf" value="{csrf}">
                    <button class="button-quiet">로그아웃</button>
                  </form>
                </div></header><main class="dashboard-main">
                  <nav class="admin-tabs" aria-label="관리 메뉴">
                    <a href="/admin"{roster_current}>참가자 명단</a>
                    <a href="/admin/checkins" target="_blank" rel="noopener"{" aria-current='page'" if in_checkins else ""}>실시간 접수 현황 ↗</a>
                    <a href="/admin/messages"{messages_current}>알림톡 발송</a>
                    <a href="/admin/raffle"{raffle_current}>행운권 추첨</a>
                  </nav>
                  <h1>{title}</h1>{content}</main>"""
        elif layout == "ticket":
            header = f'<div class="brand ticket-brand">{mark}<span>{event}<small>남양주시장애인복지관</small></span></div>'
            if invitation:
                header = """<nav class="invitation-links" aria-label="초대장 메뉴">
                    <a href="#personal-ticket">내 참가권 바로가기 ↓</a><a href="/invitation.webp?v=white-suit" target="_blank" rel="noopener">초대장 크게 보기 ↗</a>
                    <a href="#directions">포스터 아래 약도 보기 ↓</a>
                  </nav><img class="invitation-poster" src="/invitation.webp?v=white-suit" width="1274" height="1800"
                    alt="2026 행복지킴이의 밤. 스무 번의 계절, Good Bye 2026 그대를 위한 밤. 천록담 출연.
                    12월 17일 목요일 오후 6시, 남양주체육문화센터 실내체육관. 식전공연, 기념식, 미니콘서트, 시상식.">"""
                header += f'<section class="event-guide ticket-map" id="directions">{VENUE_PANEL}</section>'
            frame = f"""
                <main class="ticket-shell" id="live-ticket">
                  {header}
                  <article class="ticket-card" id="personal-ticket" data-live>
                    <h1>{title}</h1>{content}
                  </article>
                </main>"""
        else:
            frame = f"""
                <main class="login-shell">
                  <section class="login-art" aria-label="{event}">
                    <p class="event-year">2026</p>
                    <p class="event-name">{event}</p>
                    <p class="event-host">남양주시장애인복지관</p>
                  </section>
                  <section class="login-panel"><h1>{title}</h1>{content}</section>
                </main>"""
        live = status == 200 and ((layout == "ticket" and self.command == "GET") or urlsplit(self.path).path in ("/admin", "/admin/messages", "/admin/raffle", "/admin/checkins"))
        revision = '"' + hashlib.sha256(frame.encode()).hexdigest()[:24] + '"' if live else ""
        if live and self.command == "GET" and self.headers.get("If-None-Match") == revision:
            self.respond(304, headers={"ETag": revision})
            return
        script = '<script defer src="/live.js"></script>' if live or 'id="selected-reminder"' in frame else ""
        if invitation:
            script += '<script defer src="/venue.js"></script>'
        if urlsplit(self.path).path == "/admin/raffle" and layout == "dashboard":
            script += '<script defer src="/raffle.js"></script>'
        if live:
            frame += '<p id="connection-note" role="status" hidden></p>'
        revision_attribute = f" data-revision='{revision}'" if live else ""
        body = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>{title} | {event}</title><link rel="stylesheet" href="/style.css">{script}
        </head><body class="{layout}"{revision_attribute}>{frame}</body></html>""".encode()
        self.respond(status, body, "text/html; charset=utf-8", {"ETag": revision} if live else None)

    def respond(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if len(body) >= 4096 and content_type.startswith(("text/", "application/json")):
            self.send_header("Vary", "Accept-Encoding")
            if "gzip" in [v.strip() for v in self.headers.get("Accept-Encoding", "").split(",")]:
                body = gzip.compress(body, compresslevel=1)
                self.send_header("Content-Encoding", "gzip")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        asset = content_type.startswith("image/")
        self.send_header("Cache-Control", "public, max-age=300" if asset else "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; connect-src 'self'; media-src blob:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def authenticated(self):
        if not ADMIN_PASSWORD:
            self.render("관리자 설정 필요", "<p>서버에 관리자 비밀번호를 설정해 주세요.</p>", 503)
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            cookie = SimpleCookie()
        session = cookie.get("admin_session")
        if session:
            value, _, digest = session.value.partition(".")
            expires, _, nonce = value.partition("-")
            if (
                re.fullmatch(r"[0-9]{1,12}", expires) and nonce
                and int(expires) > time.time()
                and hmac.compare_digest(digest.encode(), signature(value).encode())
            ):
                return True
        self.respond(303, headers={"Location": "/admin/login"})
        return False

    def session_cookie(self, value, max_age):
        secure = railway_domain or self.headers.get("X-Forwarded-Proto") == "https"
        return f"admin_session={value}; Path=/admin; Max-Age={max_age}; HttpOnly; SameSite=Strict" + ("; Secure" if secure else "")

    def show_login(self, error="", status=200):
        feedback = f'<p role="alert">{escape(error)}</p>' if error else ""
        self.render("관리자 로그인", f"""
        <form action="/admin/login" method="post" class="application">
          <input type="hidden" name="csrf" value="{csrf}">
          <label>비밀번호<input type="password" name="password" placeholder="관리자 비밀번호" autocomplete="current-password" required></label>
          {feedback}<button>로그인 <span aria-hidden="true">→</span></button>
        </form>""", status)

    def admin_redirect(self, **query):
        self.respond(303, headers={"Location": "/admin?" + urlencode(query)})

    def action_form(self, route, person_id, label, new_tab=False, snapshot=""):
        target = ' target="_blank"' if new_tab else ""
        button_style = "button-quiet"
        if route.startswith("cancel-") or route == "withdraw":
            button_style = "button-cancel"
        elif route != "ticket-link":
            button_style = "button-action"
        search = parse_qs(urlsplit(self.path).query).get("q", [""])[0][:80]
        extra = f'<input type="hidden" name="q" value="{escape(search)}">' if search else ""
        if snapshot:
            extra += f'<input type="hidden" name="snapshot" value="{snapshot}">'
        return f"""<form action="/admin/{route}" method="post"{target}>
            <input type="hidden" name="csrf" value="{csrf}">
            {extra}
            <input type="hidden" name="id" value="{person_id}"><button class="{button_style}">{label}</button></form>"""

    def reset_delivery_form(self, row, stage):
        if (row["status"] if stage == "ticket" else row["delivery"]) not in RESETTABLE:
            return ""
        title = STAGES.get(stage, "참가권")
        search = parse_qs(urlsplit(self.path).query).get("q", [""])[0][:80]
        return f"""<details class="delivery-reset" id="reset-{stage}-{row['id']}">
            <summary>발송 기록 초기화</summary>
            <form action="/admin/reset-delivery" method="post">
            <input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="stage" value="{stage}">
            <input type="hidden" name="id" value="{row['id']}">
            <input type="hidden" name="q" value="{escape(search)}">
            <input type="hidden" name="snapshot" value="{delivery_snapshot(row, stage)}">
            <small>이미 요청한 메시지는 회수되지 않습니다. 전체 발송이나 예약 발송에 다시 포함되어 중복 수신할 수 있습니다.</small>
            <label class="check"><input type="checkbox" name="confirm" value="yes" required>
            {escape(row['name'])}님의 {title} 기록만 초기화합니다.</label>
            <button class="button-cancel">발송 전으로 변경</button></form></details>"""

    def matching_participants(self, rows, search):
        phone_search = re.sub(r"[ -]", "", search)
        for row in rows:
            details = f"{row['name']} {row['phone']} {row['ticket']} {row['category'] or '미분류'}".casefold()
            if not search or search in details or (phone_search and phone_search in row["phone"]):
                yield row

    def messages_redirect(self, **query):
        self.respond(303, headers={"Location": "/admin/messages?" + urlencode(query)})

    def show_ticket_log(self, error=""):
        feedback = f'<p role="alert">{escape(error)}</p>' if error else ""
        search = '<input type="search" id="ticket-log-search" placeholder="이름 또는 전화번호 끝 4자리 검색" aria-label="예약자 검색">'
        self.render("초대장 예약 로그", NOTICE_NAV + feedback + search + ticket_log(), layout="dashboard")

    def show_schedules(self, notice=""):
        with database() as db:
            db.execute("BEGIN")
            schedule = db.execute("SELECT * FROM reminder_schedule WHERE id=1").fetchone()
            jobs = reminder_jobs(db)
            rows = notice_rows(db, "reminder")
        full = all_reminder_summary(schedule, rows, jobs)
        waiting = sum(job["state"] == "waiting" for job in jobs)
        selected = self.selected_reminder_panel([], None, rows, history_jobs=jobs, full_schedule=schedule)
        worker = "발송 작업 실행 중" if sender and sender.is_alive() else "발송 작업 중지 · 솔라피 설정과 서버를 확인하세요"
        feedback = f'<p role="status">{escape(notice)}</p>' if notice else ""
        self.render("예약 확인 및 취소", f"""{NOTICE_NAV}{feedback}
            <section class="schedule-board" data-live id="live-schedules">
              <div class="participant-edit">
                <h2>전날 안내 · 한국시간</h2>
                <strong>{worker}</strong><p>{schedule_storage()}<br>저장 위치 · {escape(str(DB))}</p>
                <a href="/admin/messages?stage=reminder">예약 등록·변경 및 발송 결과 보기 →</a>
              </div>
              <div class="participant-edit">{full}</div>
              <div class="participant-edit"><h2>선택 예약 · 대기 {waiting}건</h2>
                <p>예약을 펼치면 대상과 제외 사유를 볼 수 있습니다. 처리 내역은 최근 10건까지 표시됩니다.</p>
                {selected or "선택 예약 내역이 없습니다."}
              </div>
              <p>대기열 등록 전까지만 취소할 수 있습니다. 대기열 등록은 카카오톡 수신 완료를 뜻하지 않습니다.</p>
            </section>""", layout="dashboard")

    def selected_reminder_panel(self, ready, today, rows, *, history_jobs=None, full_schedule=None):
        jobs = history_jobs
        if jobs is None:
            with database() as db:
                jobs = reminder_jobs(db)
                full_schedule = db.execute("SELECT * FROM reminder_schedule WHERE id=1").fetchone()
        available = {recipient_key(r): r for r in ready}
        by_key = {recipient_key(r): r for r in rows}
        by_person = {reminder_identity(r): r for r in rows}
        pending = set()
        history = []
        for job in jobs:
            due = datetime.fromtimestamp(job["due"], KST).strftime("%Y-%m-%d %H:%M")
            keys = json.loads(job["recipients"])
            waiting = job["state"] == "waiting"
            audit = json.loads(job["audit"] or "{}")
            items = []
            eligible = 0
            for key in keys:
                entry = audit.get(key, {})
                row = by_key.get(key) or by_person.get(entry.get("person"))
                name = "현재 명단과 연결 불가"
                current = ""
                if row:
                    name = f"{row['name']} ({row['phone'][-4:] or '번호 없음'})"
                    current = labels.get(row["delivery"], "발송 전")
                    if row["delivery"] and not row["notice_expiry"]:
                        current += " · 즉시 발송 기록"
                    if row["notice_code"]:
                        current += " · " + str(row["notice_code"])
                    problem = notice_problem(row, "reminder")
                    if problem:
                        current += " · " + problem
                outcome = ""
                if waiting:
                    reason = reminder_exclusion(row, key)
                    if (not reason and full_schedule and full_schedule["state"] == "waiting"
                            and full_schedule["due"] < job["due"]
                            and not all_reminder_reason(row, full_schedule["scope"])):
                        reason = "앞선 전체 예약 우선"
                    eligible += not reason
                    outcome = "현재 제외 예정 · " + reason if reason else "예약 중"
                elif "reason" in entry:
                    outcome = "제외 · " + entry["reason"] if entry["reason"] else "대기열 등록"
                detail = f"<small>현재 전날 안내 · {escape(current)}</small>" if current else ""
                items.append(f"<li><strong>{escape(name)}</strong> {escape(outcome)}{detail}</li>")
            cancel = note = ""
            if waiting:
                pending.update(keys)
                result = f"선택 예약 {len(keys)}명 · 현재 예상 {eligible}명"
                if job["due"] <= time.time():
                    result += " · 예약 시각 경과"
                cancel = schedule_cancel_form(job["version"], True, due)
            else:
                result = f"선택 {len(keys)}명 · 대기열 등록 {job['queued']}명 · 제외 {len(keys)-job['queued']}명"
                if job["state"] == "expired":
                    result += " · 기한 종료"
                if not audit:
                    note = "<p>이전 예약은 개인별 처리 기록이 없어 현재 상태만 표시합니다. 정보가 변경되거나 삭제된 사람은 확인이 어려울 수 있습니다.</p>"
            expanded = " open" if not waiting and len(keys) > job["queued"] else ""
            history.append(f"""<details class="reminder-history" id="job-{job['version']}"{expanded}>
                <summary>{due} · {result} — 명단 보기</summary>
                {note}<ul>{''.join(items)}</ul>{cancel}</details>""")
        if history_jobs is not None:
            return "".join(history)
        options = "".join(f"""<label class="check"><input type="checkbox" name="recipient" value="{key}">
            <strong>{escape(r['name'])}</strong> {escape(r['phone'])}</label>"""
            for key, r in available.items() if key not in pending)
        return f"""<section class="participant-edit selected-reminder">
            <h2>선택 예약 발송</h2>
            <div id="live-selected-jobs" data-live>{''.join(history)}</div>
            <form id="selected-reminder" method="post" action="/admin/schedule-reminder">
              <input type="hidden" name="csrf" value="{csrf}">
              <p>전체 예약과 별도로 저장됩니다. 먼저 발송한 사람은 이후 예약에서 제외됩니다.</p>
              <input type="search" aria-label="예약 대상 검색" placeholder="이름 또는 전화번호 검색">
              <div class="recipient-list" id="live-recipients" data-live>{options or "선택 가능한 미발송 참가자가 없습니다."}</div>
              <output aria-live="polite">선택 0명</output>
              <div class="fields"><label>발송 날짜<input name="day" type="date" min="{today}" value="{today}" required></label>
              <label>시각 (한국시간)<input name="clock" type="time" required></label></div>
              <label class="check"><input type="checkbox" name="confirm" value="yes" required>
              테스트도 실제 알림톡이 발송되며 비용이 발생합니다.</label>
              <button name="action" value="save-selected">선택한 사람만 예약</button>
            </form></section>"""

    def reminder_schedule_panel(self, ready, rows):
        with database() as db:
            schedule = db.execute("SELECT * FROM reminder_schedule WHERE id=1").fetchone()
        state = schedule["state"] if schedule else ""
        today = datetime.now(KST).date()
        scheduled = datetime.fromtimestamp(schedule["due"], KST) if schedule else None
        day = scheduled.date() if state == "waiting" else max(today, REMINDER_DAY.date())
        clock = scheduled.strftime("%H:%M") if state == "waiting" else ""
        due = scheduled.strftime("%Y-%m-%d %H:%M") if scheduled else ""
        status = {"waiting": f"{due} 발송 예약 중", "processed": f"{due} 대기열 등록 완료 · {schedule['queued'] if schedule else 0}명",
                  "expired": "예약 기한 종료", "canceled": "예약 취소"}.get(state, "예약 없음")
        if state == "waiting" and schedule["scope"] == "activity":
            status += " · 기존 활동지원사 예약입니다. 전체 대상으로 변경하려면 예약 변경을 누르세요."
        hidden = f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="version" value="{schedule["version"] if schedule else ""}">'
        cancel = schedule_cancel_form(schedule["version"], False, due) if state == "waiting" else ""
        return self.selected_reminder_panel(ready, today, rows) + f"""<section id="live-reminder-schedule" data-live class="participant-edit">
            <h2>전체 예약 발송</h2><p>한국시간 · {status}</p>
            <form class="application" action="/admin/schedule-reminder" method="post">{hidden}
              <label>발송 날짜<input name="day" type="date" min="{today}" value="{day}" required></label>
              <label>발송 시각<input name="clock" type="time" value="{clock}" required></label>
              <small>‘내일’ 문구가 들어간 안내는 행사 전날로 예약하세요. 발송은 선택한 날짜 자정까지 진행됩니다.</small>
              <label class="check"><input type="checkbox" name="confirm" value="yes" required>
                예약 시각의 명단에서 발송 가능한 미발송 참가자 전체에게 보냅니다.</label>
              <button name="action" value="save">{"예약 변경" if state == "waiting" else "전체 발송 예약"}</button>
            </form>{cancel}</section>"""

    def show_notices(self, stage, notice=""):
        with database() as db:
            rows = notice_rows(db, stage)
        ready = [r for r in rows if not r["delivery"] and not notice_problem(r, stage)]
        def send_form(targets, label, person_id=""):
            confirmation = "" if person_id else '<label class="check"><input type="checkbox" name="confirm" value="yes" required> 발송 대상과 인원을 확인했습니다.</label>'
            return f"""<form method="post" action="/admin/send-notices">
                <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="stage" value="{stage}">
                <input type="hidden" name="id" value="{person_id}">
                <input type="hidden" name="snapshot" value="{notice_snapshot(stage, targets)}">
                {confirmation}<button>{label}</button></form>"""
        person_heading = "참가자"
        forms = []
        with database() as db:
            saved = {(r["account"], r["stage"]): r["template"] for r in db.execute("SELECT * FROM notice_templates")}
        modes = [(stage, "공통")]
        modes.extend([(stage + "_solo", "단독"), (stage + "_paired", "동반")])
        for account in (("welfare", "activity") if separate_activity else ("welfare",)):
            for setting, label in modes:
                key = stage + "_common" if setting == stage else setting
                current = saved.get((account, setting), os.environ.get(template_prefix(account) + NOTICE_KEYS[key], "").strip())
                status = "설정됨" if providers[account].get(key) else ("계정 인증 설정 확인 필요" if current else "미설정")
                forms.append(f"""<form method="post" action="/admin/notice-template">
                    <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="stage" value="{stage}">
                    <input type="hidden" name="setting" value="{setting}">
                    <input type="hidden" name="account" value="{account}"><label>{account_labels[account]} · {label} · {status}
                    <input name="template" value="{escape(current, quote=True)}" maxlength="128"></label>
                    <button>템플릿 ID 저장</button></form>""")
        records = []
        for row in rows:
            state = labels.get(row["delivery"], "발송 전")
            problem = notice_problem(row, stage)
            action = ""
            if not problem and row["delivery"] in (None, "failed"):
                action = send_form([row], "다시 발송" if row["delivery"] else "한 명 발송", row["id"])
            companion = row["guest"] or ("단독" if row["companion_id"] == 0 else "동반" if row["companion_id"] == UNLINKED_COMPANION else "미지정")
            edit = f'<a href="/admin/participants/edit?id={row["id"]}&amp;from={stage}">참석 형태 변경</a>'
            if action:
                variant = selected_notice_variant(row, stage)
                template_label = {"solo": "단독", "paired": "동반", "common": "공통"}[variant.split("_")[1]]
                action = f"<small>발송할 템플릿 · {template_label}</small>" + action
            action += self.reset_delivery_form(row, stage)
            records.append(f"""<tr><td data-label="{person_heading}">{escape(row['name'])}</td>
                <td data-label="전화번호">{escape(row['phone'])}</td><td data-label="참석 형태">{escape(companion)} {edit}</td>
                <td data-label="발송 상태">{state}<small>{escape(problem or row['notice_code'] or '')}</small>{action}</td></tr>""")
        bulk = send_form(ready, f"미발송 {len(ready)}명에게 {STAGES[stage]} 발송") if ready else "현재 발송할 미발송 대상이 없습니다."
        failed = sum(r["delivery"] == "failed" for r in rows)
        confirmed = sum(r["delivery"] == "confirmed" for r in rows)
        reasons = Counter(notice_problem(r, stage) for r in rows if not r["delivery"])
        reasons.pop("", None)
        excluded = sum(reasons.values())
        explanation = "".join(f"<li>{escape(reason)} · {count}명</li>" for reason, count in reasons.most_common())
        if explanation:
            explanation = f"<strong>미발송 대상에서 제외된 이유</strong><ul>{explanation}</ul>"
        if not rows:
            explanation = "<p>등록된 참가자가 없습니다.</p>"
        elif not ready and not excluded:
            explanation = "<p>모든 참가자에게 이미 발송 기록이 있습니다. 실패한 건은 명단에서 개별 재발송할 수 있습니다.</p>"
        pending = len(rows) - len(ready) - confirmed - failed - excluded
        summary = (f"발송 가능 {len(ready)}명 · 진행 및 확인 대기 {pending}명 · 수신 완료 {confirmed}명"
                   f" · 실패 {failed}명 · 발송 제외 {excluded}명")
        feedback = f'<p role="status">{escape(notice)}</p>' if notice else ""
        self.render(STAGES[stage] + " 알림톡", f"""
            {NOTICE_NAV}{feedback}
            <details class="participant-edit"><summary>{STAGES[stage]} 템플릿 설정</summary>
            <p>전체 참가자에게 보낼 승인 템플릿 ID를 입력하세요. {"참석 형태에 맞는 템플릿이 있으면 우선 사용하고, 그 외에는 공통 템플릿을 사용합니다." if stage == "receipt" else "공통 템플릿을 설정하면 단독·동반 모두 공통 문구를 사용합니다."} 비워서 저장하면 Railway 설정을 사용합니다.</p>
            {''.join(forms)}</details>
            {self.reminder_schedule_panel(ready, rows) if stage == "reminder" else ""}
            <div id="live-notice-queue" data-live><p>{summary}</p>{explanation}{bulk}</div>
            <div class="table-wrap"><table><thead><tr><th>{person_heading}</th><th>전화번호</th><th>참석 형태</th><th>발송 상태</th></tr></thead>
            <tbody id="live-notices" data-live>{''.join(records) or '<tr><td colspan="4">표시할 참가자가 없습니다.</td></tr>'}</tbody>
            </table></div>""", layout="dashboard")

    def show_checkins(self):
        with database() as db:
            db.execute("BEGIN")
            total, arrived = db.execute("""SELECT count(*),count(arrived_at)
                FROM applications WHERE canceled_at IS NULL""").fetchone()
            rows = db.execute("""SELECT e.*,a.name,substr(a.phone,-4) AS suffix
                FROM checkin_events e JOIN applications a ON a.id=e.person_id
                ORDER BY e.seq DESC LIMIT 50""").fetchall()
        items = []
        for row in rows:
            when = datetime.fromisoformat(row["created_at"]).replace(tzinfo=timezone.utc).astimezone(KST)
            suffix = f"({escape(row['suffix'])})" if row["suffix"] else "번호 없음"
            items.append(f"""<li data-seq="{row['seq']}" data-action="{row['action']}">
              <time>{when:%m.%d} <b>{when:%H:%M:%S}</b></time>
              <span><strong>{escape(row['name'])}</strong> {suffix}</span>
              <small>{escape(row['source'])}</small><em>{CHECKIN_LABELS[row['action']]}</em></li>""")
        self.render("실시간 접수 현황", f"""
            <section id="checkin-monitor">
              <div class="monitor-controls">
                <button id="checkin-sound" aria-pressed="false">🔔 소리 켜기</button>
                <label class="check"><input id="checkin-speech" type="checkbox">이름 음성 안내</label>
                <button class="button-quiet" id="checkin-preview">미리 듣기</button>
                <button class="button-quiet" id="checkin-fullscreen">전체화면</button>
              </div>
              <p id="sound-note" role="status">소리 켜기를 누르면 새 접수마다 띵동 소리가 납니다. 이 창을 화면에 띄워 두세요.</p>
              <details id="voice-settings">
                <summary>음성 설정 · 목소리와 안내 문구</summary>
                <div class="voice-options">
                  <label>한국어 목소리<select id="voice-choice"></select></label>
                  <label>읽는 속도<select id="voice-rate">
                    <option value="0.8">느리게</option><option value="1">보통</option>
                    <option value="1.2">빠르게</option><option value="1.4">더 빠르게</option>
                  </select></label>
                  <label>높낮이<select id="voice-pitch">
                    <option value="0.8">낮게</option><option value="1">보통</option><option value="1.2">높게</option>
                  </select></label>
                  <label class="voice-text">안내 문구<input id="voice-text" maxlength="80" value="{{이름}} 님, 접수가 완료되었습니다."></label>
                </div>
                <p>이름을 읽을 자리에 <b>{{이름}}</b>을 넣으세요. 빼면 문구만 읽습니다. 설정은 이 브라우저에 저장됩니다.</p>
                <div class="monitor-controls">
                  <button id="voice-test">음성 미리 듣기</button>
                  <button id="voice-reset" class="button-quiet">기본값으로 복원</button>
                </div>
              </details>
              <p id="monitor-network" role="alert"></p>
              <div id="checkin-feed" data-live>
                <div class="monitor-summary"><strong>접수 완료 {arrived}명</strong>
                <span>미접수 {total-arrived}명 · 전체 {total}명</span></div>
                <h2>최근 접수 기록 <small>최신 50건 · 한국시간</small></h2>
                <ol aria-live="polite" aria-relevant="additions">{''.join(items)}</ol>
                {"" if items else "<p>첫 접수를 기다리고 있습니다.</p>"}
              </div>
            </section>""", layout="dashboard")

    def raffle_state(self, demo):
        mode = "demo" if demo else "live"
        with database() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT * FROM raffle_sessions WHERE mode=?", (mode,)).fetchone()
            candidates = list(raffle_candidates(db, demo).values()) if session["rolling"] else []
            if demo:
                row = db.execute("SELECT * FROM demo_winners ORDER BY round DESC LIMIT 1").fetchone()
                label = DEMO_PLAYERS[row["person_id"]] if row else ""
                name, _, suffix = label.rpartition("(")
                suffix = suffix.rstrip(")")
            else:
                row = db.execute("""SELECT w.round,w.passed,a.name,substr(a.phone,-4) AS suffix FROM raffle_winners w
                    LEFT JOIN applications a ON a.id=w.person_id ORDER BY w.round DESC LIMIT 1""").fetchone()
                name = (row["name"] or "삭제된 참가자") if row else ""
                suffix = (row["suffix"] or "") if row else ""
        rolling = session["rolling"]
        payload = {"start": session["start_ms"], "serverTime": int(time.time()*1000),
                   "candidates": candidates, "epoch": session["epoch"], "phase": "rolling" if rolling else "winner" if row else "idle",
                   "round": rolling or (row["round"] if row else 1), "name": "" if rolling else name,
                   "suffix": "" if rolling else suffix, "passed": bool(row and row["passed"] and not rolling),
                   "elapsed": max(0, int(time.time()*1000) - session["stopped_ms"])}
        self.respond(200, json.dumps(payload).encode(), "application/json")

    def raffle_board(self, heading):
        return f"""<header class="gala-title"><span>2026 행복지킴이의 밤</span>
          <h1>스무 번의 계절, <em>Good Bye 2026</em><br>그대를 위한 밤 <small>feat. 천록담</small></h1></header>
          <p class="show-round" data-heading="{heading}"></p>
          <div class="winner-line"><div class="name-reels" aria-hidden="true"></div><b class="phone-suffix" aria-hidden="true"></b></div>
          <p class="show-result" aria-live="polite"></p>
          <p class="confirm-winner">‘이름’과 ‘전화번호’를 반드시 확인해주세요</p>"""

    def raffle_screen(self, demo):
        mode = "demo" if demo else "live"
        heading = "테스트 룰렛" if demo else "행운권 추첨"
        body = f"""<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>{heading} · 관객 화면</title><link rel="stylesheet" href="/style.css"><script defer src="/raffle.js"></script>
        <body class="projection"><main class="raffle-show" data-mode="{mode}">
        {self.raffle_board(heading)}
        </main><aside class="projection-tools"><label>배경음악 선택<input id="raffle-track" type="file" accept="audio/*"></label>
        <audio id="raffle-audio" loop></audio><button id="fullscreen">전체화면 · 소리 켜기</button></aside>
        <p id="stage-network" role="status"></p></body></html>"""
        self.respond(200, body.encode(), "text/html; charset=utf-8")

    def show_raffle(self, result="", reveal="", demo=False):
        mode = "demo" if demo else "live"
        with database() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT * FROM raffle_sessions WHERE mode=?", (mode,)).fetchone()
            epoch, rolling = session["epoch"], session["rolling"]
            busy = raffle_busy(session)
            candidates = raffle_candidates(db, demo)
            if demo:
                winners = db.execute("SELECT * FROM demo_winners ORDER BY round DESC").fetchall()
            else:
                winners = db.execute("""SELECT w.*, a.name, a.phone FROM raffle_winners w
                    LEFT JOIN applications a ON a.id=w.person_id ORDER BY w.round DESC""").fetchall()
        next_round = winners[0]["round"] + 1 if winners else 1
        hidden = f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="mode" value="{mode}"><input type="hidden" name="epoch" value="{epoch}">'
        items = []
        for w in winners:
            if (not rolling and w == winners[0] and session["start_ms"]
                    and time.time()*1000 < session["start_ms"] + RAFFLE_REVEAL_MS):
                items.append("<li>당첨자 공개 중…</li>")
                continue
            if demo:
                identity = DEMO_PLAYERS[w["person_id"]]
            else:
                identity = w["name"] or "삭제된 참가자"
                if w["phone"]:
                    identity += f"({w['phone'][-4:]})"
            label = "부재 패스" if w["passed"] else "당첨"
            pass_button = "" if w["passed"] else f"""<form action="/admin/raffle" method="post">{hidden}
                <input type="hidden" name="round" value="{w['round']}"><button class="button-quiet" name="operation" value="pass">부재 패스</button></form>"""
            items.append(f"<li><strong>{w['round']}회 · {escape(identity)}</strong><small>{label} · {kst(w['drawn_at'])}</small>{pass_button}</li>")
        reset_label = "테스트 기록 초기화" if demo else "실제 추첨 기록 초기화"
        message = {"already-drawn": "추첨 상태가 변경되었습니다. 현재 회차를 확인해 주세요.",
                   "empty": "추첨할 참가자가 없습니다."}.get(result, "")
        if result == "reset" and not winners and not busy:
            message = f"{reset_label} 완료 · 1회부터 다시 시작할 수 있습니다."
        if busy or not winners:
            reason = "추첨 종료 후 초기화 가능" if busy else "초기화할 기록 없음"
            reset = f"""<div class="raffle-reset-off"><button disabled>{reset_label}</button>
                <small>{reason}</small></div>"""
        else:
            scope = ("실제 추첨 기록은 그대로 유지됩니다." if demo else
                     "참여 확인·도시락·알림톡 기록은 유지됩니다. 이전 당첨자와 패스된 분도 현재 참여 확인 상태라면 다시 추첨 대상에 포함됩니다.")
            reset = f"""<details id="raffle-reset"><summary>{reset_label}</summary>
                <form action="/admin/raffle" method="post">{hidden}
                  <input type="hidden" name="round" value="{next_round}">
                  <p>{scope}</p>
                  <label class="check"><input type="checkbox" name="confirm" value="yes" required>
                  {"테스트" if demo else "실제"} 당첨·부재 패스 기록 {len(winners)}건을 모두 삭제합니다. 되돌릴 수 없습니다.</label>
                  <button class="button-cancel" name="operation" value="reset">기록 삭제 후 1회부터 다시 시작</button>
                </form></details>"""
        heading = "테스트 룰렛" if demo else "행운권 추첨"
        switch = '<a href="/admin/raffle">실제 행운권 추첨으로</a>' if demo else '<a href="/admin/raffle?mode=demo">테스트 룰렛 · 가상 5명</a>'
        self.render(heading, f"""
          <div class="raffle-tools">{switch}<a href="/admin/raffle/screen?mode={mode}" target="_blank" rel="noopener">관객 전광판 열기 ↗</a></div>
          <p>{"가상 참가자 5명으로 연습합니다. 실제 추첨 기록에는 영향이 없습니다." if demo else "현장 참여 확인이 완료된 사람을 대상으로 추첨합니다."}</p>
          <div class="raffle-tools">
            <label class="check"><input type="checkbox" id="local-score"{" checked" if demo else ""}>이 화면에서 효과음 재생</label>
            <button class="button-quiet" id="local-fullscreen">전체화면으로 추첨</button>
            <small>전광판을 함께 쓰면 이 화면의 소리를 끄고 전광판에서 ‘전체화면 · 소리 켜기’를 누르세요.</small>
          </div>
          <div id="raffle-console">
          <button id="leave-console" class="button-quiet">전체화면 종료</button>
          <p id="stage-network" role="status"></p>
          <section class="raffle-show controller-show" data-mode="{mode}">
            {self.raffle_board(heading)}
          </section>
          <div id="live-raffle" data-live class="raffle-panel">
            <form action="/admin/raffle" method="post">{hidden}
                <input type="hidden" name="round" value="{next_round}">
                <button name="operation" value="auto"{' disabled' if busy or not candidates else ''}>
                {'자동 추첨 중…' if busy else '추첨 시작'}</button>
                <span>제 {rolling or (next_round - 1 if busy else next_round)}회 · {'진행 중' if busy else f'대상 {len(candidates)}명'}</span>
            </form>
            <p role="status">{message}</p>
            <div class="raffle-results-heading"><h2>당첨 결과</h2>{reset}</div>
            {('<ul>' + ''.join(items) + '</ul>') if items else '<p>아직 당첨자가 없습니다.</p>'}
          </div></div>""", layout="dashboard")

    def show_messages(self, notice="", status=200, search=""):
        with database() as db:
            db.execute("BEGIN")
            rows = ticket_round_rows(db)
            waiting = {r["id"]: r["next_due"] for r in rows if r["next_due"] is not None}
        records = []
        now = time.time()
        for row in self.matching_participants(rows, search):
            person_id = row["id"]
            ticket_actions = ""
            ticket_status = f'<span class="status {row["status"]}">{labels[row["status"]]}</span>'
            if row["code"]:
                ticket_status += f'<small>{escape(row["code"])}</small>'
            if separate_activity:
                funding = row["ticket_account"] or account_for(row["category"])
                ticket_status += f'<small>{account_labels.get(funding, "구분 등록 필요")}</small>'
            if not row["canceled_at"] and row["status"] in ("pending", "unknown") and ticket_retry_wait_elapsed(row, now):
                ticket_status += "<small>솔라피에서 실패가 확인된 경우에만 정리하세요.</small>"
                ticket_actions += self.action_form("mark-ticket-failed", person_id, "실패로 정리")
            if person_id in waiting:
                ticket_status = f'<a href="/admin/messages?stage=ticket-log">예약 중 · {ticket_schedule_time(waiting[person_id])}</a>'
            elif ticket_can_send(row, now):
                button = "확인 링크 발송" if row["status"] == "confirmed" else "참가권 발송"
                if row["status"] in ("pending", "unknown") and row["reference"]:
                    button = "결과 확인 후 실패 시 재발송"
                ticket_actions += self.action_form("send", person_id, button, snapshot=bulk_snapshot([row]))
            ticket_actions += self.reset_delivery_form(row, "ticket")
            arrival_message = "—"
            if row["arrived_at"] or row["arrival_status"] != "new":
                delivery = row["arrival_status"]
                arrival_message = f'<span class="status {delivery}">{labels[delivery]}</span>'
                if separate_activity and row["arrival_account"]:
                    arrival_message += f'<small>{account_labels.get(row["arrival_account"], "")}</small>'
                if row["arrival_code"]:
                    arrival_message += f'<small>{escape(row["arrival_code"])}</small>'
                if row["phone"] and not row["canceled_at"] and row["arrived_at"] and provider_for(row["category"], arrival=True) and delivery in ("new", "failed"):
                    arrival_message += self.action_form("send-arrival", person_id, "도착 알림톡 발송", snapshot=bulk_snapshot([row]))
            if not row["phone"]:
                ticket_status = arrival_message = "전화번호 없음 · 발송 제외"
                ticket_actions = ""
            category = row["category"] or "미분류"
            withdrawn = '<small>참여 취소</small>' if row["canceled_at"] else ""
            records.append(f"""<tr>
              <td data-label="이름" class="person-name">{escape(row['name'])}<small>{escape(category)}</small>{withdrawn}</td>
              <td data-label="휴대전화">{escape(row['phone'])}</td>
              <td data-label="참가권 알림톡">{ticket_status}<div class="row-actions">{ticket_actions}</div></td>
              <td data-label="도착 알림톡">{arrival_message}</td>
            </tr>""")
        active_rows = [row for row in rows if row["canceled_at"] is None]
        unsent_rows = [row for row in active_rows if row["status"] == "new" and row["phone"] and row["id"] not in waiting]
        ready = [row for row in unsent_rows if provider_for(row["category"])]
        bulk = ""
        if ready:
            funding = ""
            if separate_activity:
                activity_count = sum(account_for(row["category"]) == "activity" for row in ready)
                funding = f"<p>활동지원사 계정 {activity_count}명 · 복지관 계정 {len(ready) - activity_count}명</p>"
            bulk = f"""<form action="/admin/send-all" method="post" class="application">
              <input type="hidden" name="csrf" value="{csrf}">
              <input type="hidden" name="through_id" value="{rows[0]['id']}">
              <input type="hidden" name="snapshot" value="{bulk_snapshot(ready)}">
              <h3>미발송자만 일괄 발송</h3><p>예약 대기 중인 사람을 제외한 미발송 대상에게 지금 보냅니다.</p>
              {funding}
              <label class="check"><input type="checkbox" name="confirm" value="yes" required> 발송 대상과 템플릿을 확인했습니다.</label>
              <button>{len(ready)}명에게 즉시 일괄 발송</button>
            </form>"""
        missing = []
        if not providers["welfare"].get(False) or not providers["welfare"].get(True):
            missing.append("복지관 계정 알림톡 설정")
        if separate_activity and (not providers["activity"].get(False) or not providers["activity"].get(True)):
            missing.append("활동지원사 전용 계정 알림톡 설정")
        blocked = len(unsent_rows) - len(ready)
        if blocked:
            missing.append(f"발송 대상 제외 {blocked}명 (구분 및 계정 설정 확인)")
        provider_notice = f"<p class='notice' role='status'>솔라피 연결 대기 <span>{' · '.join(missing)}</span></p>" if missing else ""
        contents = "".join(records) or '<tr><td colspan="4">표시할 참가자가 없습니다.</td></tr>'
        bulk_panel = f'<section class="forms alimtalk-bulk" aria-label="일괄 발송 설정">{bulk}</section>' if bulk else ""
        feedback = f'<p class="notice feedback" role="{"alert" if status >= 400 else "status"}">{escape(notice)}</p>' if notice else ""
        history_count = sum(r["status"] != "new" for r in rows)
        reset_control = ""
        if history_count:
            busy = any(r["status"] in ("queued", "sending") for r in rows)
            reset_control = '<p>발송 대기열 처리가 끝나면 초기화할 수 있습니다.</p>' if busy else f"""
                <form action="/admin/reset-ticket-history" method="post" class="application">
                  <input type="hidden" name="csrf" value="{csrf}">
                  <input type="hidden" name="snapshot" value="{reset_snapshot(rows)}">
                  <p>이미 솔라피에 접수된 메시지는 이후에도 도착할 수 있습니다. 초기화한 참가자는 다음 일괄 발송 대상에 다시 포함될 수 있습니다.</p>
                  <label class="check"><input type="checkbox" required name="confirm" value="yes">
                    전체 명단의 참가권 알림톡 기록 {history_count}건을 발송 전으로 변경합니다.</label>
                  <button class="button-cancel">참가권 발송 기록 초기화</button>
                </form>"""
        self.render("알림톡 발송", f"""
            {NOTICE_NAV}{feedback}{provider_notice}
            {ticket_booking_panel([r for r in active_rows if ticket_round_eligible(r)], waiting)}
            <p class="test-link"><a href="/admin/test-alimtalk">알림톡 테스트 발송</a></p>
            <details><summary>테스트용 발송 기록 초기화</summary>
              <div id="live-reset" data-live>{reset_control or '초기화할 참가권 발송 기록이 없습니다.'}</div>
            </details>
            <div id="live-bulk" data-live>{bulk_panel}</div>
            <section class="roster messages-roster">
              <div class="roster-header">
                <div><h2>발송 대상</h2><span class="live-indicator">자동 갱신</span></div>
                <form action="/admin/messages" class="search">
                  <input aria-label="참가자 검색" name="q" type="search" maxlength="80" value="{escape(search)}" placeholder="이름, 전화번호, 구분 또는 참가권 번호">
                  <button class="button-quiet">검색</button>
                </form>
              </div>
              <div class="table-wrap"><table><thead><tr><th>이름</th><th>휴대전화</th>
              <th>참가권 알림톡</th><th>도착 완료 알림톡</th></tr></thead>
              <tbody id="live-messages" data-live>{contents}</tbody></table></div>
            </section>
        """, status, layout="dashboard")

    def show_admin(self, notice="", status=200, search="", attendance=""):
        with database() as db:
            rows = db.execute("SELECT * FROM applications ORDER BY id DESC").fetchall()
        expanded = parse_qs(urlsplit(self.path).query).get("open", [""])[0]
        by_id = {r["id"]: r for r in rows}
        supporters = {}
        for person in rows:
            if (person["companion_id"] or 0) > 0:
                supporters.setdefault(person["companion_id"], []).append(person["name"])
        records = []
        for row in self.matching_participants(rows, search):
            if attendance and attendance_status(row) != attendance:
                continue
            category = row["category"] or "미분류"
            person_id = row["id"]
            ticket = self.action_form("ticket-link", person_id, "참가권 열기", new_tab=True)
            arrival = '<span class="status">미참석 (확인 전)</span>'
            meal = '<span class="status">미수령</span>' if row["meal_eligible"] else '<span class="status">미대상</span>'
            if row["arrived_at"]:
                arrival = f'<span class="status confirmed">참여 확인 완료</span><small>{kst(row["arrived_at"])}</small>'
                if not row["meal_at"] and not row["canceled_at"]:
                    arrival += self.action_form("cancel-arrival", person_id, "참여 확인 취소")
            if row["meal_at"]:
                meal = f'<span class="status confirmed">수령 완료</span><small>{kst(row["meal_at"])}</small>'
                if not row["meal_eligible"]:
                    meal += "<small>현재 미대상</small>"
                if not row["canceled_at"]:
                    meal += self.action_form("cancel-meal", person_id, "도시락 수령 취소")
            if not row["canceled_at"]:
                if not row["arrived_at"]:
                    arrival += self.action_form("arrive", person_id, "참여 확인")
                elif row["meal_eligible"] and not row["meal_at"]:
                    meal += self.action_form("meal", person_id, "도시락 수령 확인")
            participation = self.action_form("withdraw", person_id, "참여 취소")
            if row["canceled_at"]:
                participation = self.action_form("restore-participation", person_id, "참여 취소 되돌리기")
                arrival = f'<span class="status failed">참여 취소</span><small>{kst(row["canceled_at"])}</small>'
            guest = by_id.get(row["companion_id"])
            companion_label = ("동반 · " + guest["name"] + " · " + guest["phone"] if guest else
                               "단독" if row["companion_id"] == 0 else "동반" if row["companion_id"] == UNLINKED_COMPANION else "미지정")
            relationship = f"<div><dt>참석 형태</dt><dd>{escape(companion_label)}</dd></div>"
            if person_id in supporters:
                relationship += f"<div><dt>함께 참석하는 참가자</dt><dd>{escape(', '.join(supporters[person_id]))}</dd></div>"
            records.append(f"""<details class="person-entry" id="person-{person_id}"{" open" if expanded == str(person_id) else ""}>
              <summary><strong>{escape(row['name'])}</strong><span>{escape(row['phone'])}</span></summary>
              <dl class="person-fields">{relationship}
                <div><dt>구분</dt><dd>{escape(category)}
                  <a href="/admin/participants/edit?id={person_id}">정보 수정</a>
                  <a href="/admin/participants/delete?id={person_id}">명단 삭제</a></dd></div>
                <div><dt>참가권</dt><dd><span class="ticket-code">{escape(row['ticket'])}</span>{ticket}</dd></div>
                <div><dt>참여 확인</dt><dd>{arrival}{participation}</dd></div>
                <div><dt>도시락 수령</dt><dd>{meal}</dd></div>
              </dl></details>""")
        active_rows = [row for row in rows if row["canceled_at"] is None]
        waiting = sum(row["arrived_at"] is None for row in active_rows)
        arrived = sum(bool(row["arrived_at"]) for row in active_rows)
        meals = sum(bool(row["meal_at"]) for row in rows)
        remaining_meals = sum(row["meal_eligible"] and not row["meal_at"] for row in active_rows)
        canceled = len(rows) - len(active_rows)
        feedback = f'<p class="notice feedback" role="{"alert" if status >= 400 else "status"}">{escape(notice)}</p>' if notice else ""
        empty = "조회 조건에 맞는 참가자가 없습니다." if search or attendance else "위에서 엑셀 명단을 올리거나 한 명을 직접 등록하세요."
        contents = "".join(records) or f'<p class="roster-tools">{empty}</p>'
        options = ''.join(f'<option{" selected" if attendance == label else ""}>{label}</option>'
                          for label in ("참석", "미참석", "참여 취소"))
        self.render("참가자 관리", f"""
        <dl id="live-summary" class="metrics" data-live>
          <div><dt>전체 등록 · 취소 {canceled}명 포함</dt><dd>{len(rows)}<span>명</span></dd></div>
          <div><dt>미참석 (확인 전)</dt><dd>{waiting}<span>명</span></dd></div>
          <div><dt>참석 확인 완료</dt><dd>{arrived}<span>명</span></dd></div>
          <div><dt>도시락 수령</dt><dd>{meals}<span>명 · 미수령 {remaining_meals}명</span></dd></div>
        </dl>
        {feedback}
        <section class="forms" aria-label="참가자 등록">
          <form action="/admin/import" method="post" enctype="multipart/form-data" class="application">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="panel-heading"><h3>엑셀 명단 등록</h3><a href="/admin/template.xlsx">등록용 빈 양식 ↓</a></div>
            <p>C열에서 소속 조합을 선택하거나, 이름과 전화번호가 같은 여러 행에 지원사·지원인 소속을 각각 적으면 한 명으로 합쳐집니다. 번호가 없는 참가자와 동반 이용인은 전화번호 칸을 비워 주세요. 명단에는 등록되고 알림톡 발송에서는 제외됩니다. F·G열에 이용인 이름과 휴대전화 번호를 입력하면 연결됩니다. 새 이용인은 H열에 도시락 대상 여부를 선택하면 별도 참가자로 함께 등록됩니다.</p>
            <label>명단 파일 <input type="file" name="roster" accept=".xlsx" required></label>
            <label class="check"><input type="checkbox" name="update_existing" value="yes"> 기존 참가자의 구분·도시락·입력한 동반 정보 업데이트</label>
            <button>엑셀 명단 등록</button>
          </form>
          <form action="/admin/participants" method="post" class="application">
            <input type="hidden" name="csrf" value="{csrf}">
            <h3>참가자 직접 등록</h3>
            <div class="fields">
              <label>이름<input name="name" maxlength="50" required></label>
              <label>휴대전화 번호 (선택)<input name="phone" type="tel" maxlength="20" placeholder="번호가 없으면 알림톡 발송 제외"></label>
            </div>
            {participant_option_fields()}
            <button>한 명 등록</button>
          </form>
        </section>
        <section class="roster">
        <div class="roster-header">
          <div><h2>참가자 명단</h2><span class="live-indicator">자동 갱신</span></div>
          <a class="report-link" href="/admin/roster.xlsx">전체 명단 엑셀 다운로드</a>
        </div>
        <div class="roster-tools">
          <form action="/admin" class="roster-filter">
            <label>참석 상태<select name="attendance"><option value="">전체</option>{options}</select></label>
            <input aria-label="참가자 검색" name="q" type="search" maxlength="80" value="{escape(search)}" placeholder="이름, 전화번호, 구분 또는 참가권 번호">
            <button class="button-quiet">조회</button><a href="/admin">전체 보기</a>
          </form>
        </div>
        <div id="live-roster" data-live>{contents}</div>
        </section>""", status, layout="dashboard")

    def show_test_alimtalk(self, notice="", status=200, result_url=""):
        if test_provider:
            control = f"""
              <form action="/admin/test-alimtalk" method="post" class="test-alimtalk-form">
                <input type="hidden" name="csrf" value="{csrf}">
                <label>등록한 이름<input name="name" maxlength="50" required></label>
                <label>본인 휴대전화 번호<input name="phone" type="tel" maxlength="20" placeholder="010-1234-5678" required></label>
                <div><button>테스트 알림톡 1건 발송</button></div>
              </form>"""
        else:
            control = """<p class="notice">Railway에 복지관 솔라피 인증 정보와
              <code>SOLAPI_TEST_TEMPLATE_ID</code>를 설정한 뒤 배포해 주세요.</p>"""
        feedback = f'<p class="notice feedback" role="{"alert" if status >= 400 else "status"}">{escape(notice)}</p>' if notice else ""
        check = f'<p><a href="{escape(result_url)}">수신 결과 다시 확인</a></p>' if result_url else ""
        self.render("알림톡 테스트 발송", f"""
            <section class="participant-edit">
              <p>명단에 등록된 본인 이름과 번호를 입력하세요. 범용 템플릿으로 실제 개인 참가권 링크를 한 건 보냅니다. 행사 알림톡 발송 상태는 그대로 유지됩니다.</p>
              {feedback}{check}{control}
              <p><a href="/admin/messages">알림톡 발송으로 돌아가기</a></p>
            </section>
        """, status, layout="dashboard")

    def test_send(self, form):
        if test_provider is None:
            self.show_test_alimtalk(status=503)
            return
        try:
            name, phone = participant(form.get("name", [""])[0], form.get("phone", [""])[0])
        except ValueError as error:
            self.show_test_alimtalk(str(error), 400)
            return
        with database() as db:
            row = db.execute("SELECT id FROM applications WHERE name = ? AND phone = ? AND canceled_at IS NULL", (name, phone)).fetchone()
            path = ticket_path(db, row["id"]) if row else None
        if path is None:
            self.show_test_alimtalk("이 이름과 번호가 활성 명단에 없습니다. 관리자 명단에서 등록 상태를 확인해 주세요.", 400)
            return
        try:
            status, reference, code = test_provider.send_alimtalk(phone, {
                "#{홍길동}": name,
                "#{url}": ticket_domain + path,
            })
        except Exception as error:
            logging.warning("Test Alimtalk result unknown (%s)", type(error).__name__)
            status, reference, code = "unknown", None, ""
        if status == "pending" and reference:
            query = {"reference": reference, "proof": signature("test-alimtalk:" + reference)}
        elif status == "failed":
            query = {"result": "failed", "code": code}
        else:
            query = {"result": "unknown"}
        self.respond(303, headers={"Location": "/admin/test-alimtalk?" + urlencode(query)})

    def test_result(self, query):
        reference = query.get("reference", [""])[0]
        proof = query.get("proof", [""])[0]
        if reference and test_provider:
            if len(reference) > 160 or not hmac.compare_digest(
                proof.encode(), signature("test-alimtalk:" + reference).encode()
            ):
                self.show_test_alimtalk("이전 테스트 결과를 조회할 수 없습니다.", 400)
                return
            result_url = "/admin/test-alimtalk?" + urlencode({"reference": reference, "proof": proof})
            try:
                status, code = test_provider.status(reference)
            except Exception as error:
                logging.warning("Test Alimtalk status lookup failed (%s)", type(error).__name__)
                self.show_test_alimtalk("발송 요청은 접수됐지만 지금은 수신 결과를 조회할 수 없습니다.", result_url=result_url)
                return
            if status == "confirmed":
                self.show_test_alimtalk(f"카카오 알림톡 수신 성공 ({code})")
            elif status == "failed":
                self.show_test_alimtalk(f"카카오 알림톡 수신 실패 ({code or '응답 코드 없음'})", 400)
            else:
                self.show_test_alimtalk("발송 요청 접수 · 카카오 수신 결과 대기 중", result_url=result_url)
            return
        result = query.get("result", [""])[0]
        if result == "failed":
            code = query.get("code", [""])[0][:40]
            self.show_test_alimtalk(f"솔라피 발송 요청 실패 ({code or '응답 코드 없음'})", 400)
        elif result == "unknown":
            self.show_test_alimtalk("발송 결과를 확인할 수 없습니다. 다시 보내기 전에 솔라피 발송 내역을 확인해 주세요.", 502)
        else:
            self.show_test_alimtalk()

    def participant_edit(self, person_id, form=None, from_receipt=False, from_reminder=False):
        if not re.fullmatch(r"[0-9]{1,18}", person_id):
            self.respond(400)
            return
        with database() as db:
            person = db.execute("""
                SELECT id, name, phone, category, meal_eligible, companion_id FROM applications WHERE id = ?
            """, (int(person_id),)).fetchone()
        if person is None:
            self.render("참가자를 찾을 수 없습니다", '<p><a href="/admin">참가자 명단</a></p>', 404, layout="dashboard")
            return
        error = ""
        return_stage = "receipt" if from_receipt else "reminder" if from_reminder else ""
        phone = person["phone"]
        selected = "" if person["companion_id"] is None else str(person["companion_id"])
        category = person["category"] or ""
        meal = "대상" if person["meal_eligible"] else "미대상"
        if form is not None:
            category = " / ".join(form.get("category", []))
            meal = form.get("meal_eligible", [""])[0]
            phone = form.get("phone", [phone])[0]
            selected = form.get("companion", [""])[0]
            try:
                _, normalized_phone = participant(person["name"], phone, phone_optional=True)
                options = participant_options(category, meal)
            except ValueError as problem:
                error = str(problem)
            else:
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    valid = selected in ("", "0", str(UNLINKED_COMPANION)) or (re.fullmatch(r"[1-9][0-9]{0,17}", selected) and
                        db.execute("""SELECT 1 FROM applications WHERE id=? AND id!=? AND category='복지관 이용인'
                                   AND canceled_at IS NULL""", (selected, person_id)).fetchone())
                    current = db.execute("SELECT * FROM applications WHERE id=?", (person_id,)).fetchone()
                    if not current or participant_version(current) != form.get("version", [participant_version(person)])[0]:
                        self.render("명단이 변경되었습니다", f'<a href="/admin/participants/edit?id={person_id}">최신 정보 다시 열기</a>',
                                    409, layout="dashboard")
                        return
                    elif not valid:
                        error = "선택한 이용인의 등록 상태를 확인해 주세요."
                    elif db.execute("SELECT 1 FROM applications WHERE name=? AND phone=? AND id!=?",
                                    (person["name"], normalized_phone, person_id)).fetchone():
                        error = "같은 이름과 휴대전화 번호로 이미 등록된 참가자입니다."
                    else:
                        db.execute("""UPDATE applications SET phone=?, category=?, meal_eligible=?, companion_id=?
                            WHERE id=?""", (normalized_phone, *options, int(selected) if selected else None, person_id))
                if not error:
                    if return_stage:
                        self.messages_redirect(stage=return_stage)
                    else:
                        self.admin_redirect(event="participant-updated")
                    return
        with database() as db:
            guests = db.execute("""SELECT id,name,phone,canceled_at FROM applications WHERE category='복지관 이용인'
                AND id!=? AND (canceled_at IS NULL OR id=?) ORDER BY name,phone""", (person_id, person["companion_id"])).fetchall()
        choices = [("", "미지정"), ("0", "단독 참석"), (str(UNLINKED_COMPANION), "동반 참석 (동반자 이름 미입력)")]
        choices.extend((str(g["id"]), f"동반 · {g['name']} · {g['phone']}" + (" (참여 취소)" if g["canceled_at"] else "")) for g in guests)
        value = selected
        companion_options = "".join(f'<option value="{key}"{" selected" if key == value else ""}>{escape(label)}</option>' for key, label in choices)
        feedback = f'<p class="notice" role="alert">{escape(error)}</p>' if error else ""
        self.render("참가자 정보 수정", f"""
            <form class="participant-edit" action="/admin/participants/edit" method="post">
              <input type="hidden" name="csrf" value="{csrf}">
              <input type="hidden" name="id" value="{person['id']}">
              <input type="hidden" name="from" value="{return_stage or 'roster'}">
              <input type="hidden" name="version" value="{participant_version(person)}">
              <h2>{escape(person['name'])}</h2>
              <label>휴대전화 번호 (선택)<input name="phone" type="tel" maxlength="20" value="{escape(phone)}"
                placeholder="010-1234-5678"></label><small>번호를 비워 두면 알림톡 발송 대상에서 제외됩니다.</small>
              {participant_option_fields(category, meal)}
              <label>참석 형태<select name="companion">{companion_options}</select></label>
              {feedback}
              <div class="edit-actions"><button>저장</button><a href="/admin">참가자 명단으로 돌아가기</a></div>
            </form>
        """, 400 if error else 200, layout="dashboard")

    def delete_participant(self, person_id, form=None):
        if not re.fullmatch(r"[0-9]{1,18}", person_id):
            self.respond(400)
            return
        with database() as db:
            person = db.execute("SELECT name, phone, ticket FROM applications WHERE id = ?", (person_id,)).fetchone()
            if person is None:
                self.render("이미 명단에서 삭제된 참가자입니다", '<a href="/admin">명단으로 돌아가기</a>', 404, layout="dashboard")
                return
            if form is not None:
                if form.get("ticket") != [person["ticket"]]:
                    self.respond(400)
                    return
                db.execute("DELETE FROM applications WHERE id = ? AND ticket = ?", (person_id, person["ticket"]))
        if form is not None:
            self.admin_redirect(event="deleted")
            return
        self.render("참가자를 영구 삭제할까요?", f"""
          <form class="participant-edit" method="post" action="/admin/participants/delete">
            <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{person_id}">
            <input type="hidden" name="ticket" value="{escape(person['ticket'])}">
            <h2>{escape(person['name'])}</h2><strong>{escape(person['phone'])}</strong>
            <p>이 참가자의 등록·참석·도시락 기록이 삭제되고 참가권 링크도 만료됩니다. 삭제한 기록은 복원할 수 없습니다.</p>
            <p>불참 기록을 남기려면 명단에서 ‘참여 취소’를 선택하세요.</p>
            <div class="edit-actions"><a href="/admin">명단으로 돌아가기</a><button class="button-cancel">영구 삭제</button></div>
          </form>""", layout="dashboard")

    def ticket_token(self, path):
        match = re.fullmatch(r"/(?:confirm|arrival)/([A-Za-z0-9_-]{43})", path)
        return match[1] if match else None

    def confirmation(self, path):
        token = self.ticket_token(path)
        with database() as db:
            row = db.execute("""
                SELECT companion_id, name, phone, ticket, arrived_at, meal_at, meal_eligible, canceled_at
                FROM applications WHERE confirmation_token = ?
            """, (token,)).fetchone()
            guest = db.execute("""SELECT id,name,arrived_at,meal_eligible,meal_at FROM applications
                WHERE id=? AND category='복지관 이용인' AND canceled_at IS NULL""", (row["companion_id"],)).fetchone() if row else None
        if row is None:
            self.render("참가권을 찾을 수 없습니다", "<p>받으신 링크를 다시 확인해 주세요.</p>", 404, layout="ticket")
            return
        if row["canceled_at"]:
            self.render("참여가 취소되었습니다", "<p>참가 상태에 대해 궁금한 점은 행사 담당자에게 문의해 주세요.</p>", layout="ticket")
            return
        arrived = bool(row["arrived_at"])
        meal_received = bool(row["meal_at"])
        now = datetime.now(KST)
        before_open = not ticket_checkin_open(now)
        review = needs_staff_confirmation(now)
        prompt = ""
        if review and not arrived:
            prompt = f'<dialog aria-label="현장 담당자 확인">{staff_prompt(path, row, "onsite:" + token)}</dialog>'
        check_disabled = " disabled" if arrived or before_open else ""
        meal_disabled = " disabled" if not arrived or meal_received else ""
        check_label = "참여 확인 완료" if arrived else "참여 확인"
        meal_label = "도시락 수령 완료" if meal_received else "도시락 수령 확인"
        next_step = "참여 확인을 먼저 눌러 주세요." if not arrived else "도시락을 건넨 뒤 수령 확인을 눌러 주세요."
        if meal_received:
            next_step = "참여와 도시락 수령이 모두 확인되었습니다."
        meal_button = ""
        meal_result = ""
        if row["meal_eligible"]:
            meal_button = f'<button name="step" value="meal"{meal_disabled}>{meal_label}</button>'
            meal_result = f"<div><dt>도시락 수령</dt><dd>{kst(row['meal_at']) if meal_received else '미수령'}</dd></div>"
        elif arrived:
            next_step = "참여가 확인되었습니다."
        if before_open and not arrived:
            next_step = f"참여 확인은 {CHECK_IN_OPENS_AT:%Y년 %m월 %d일} 오후 4시(한국시간)부터 가능합니다."
        elif review and not arrived:
            next_step = "현장 접수 시 담당 선생님께 이 화면을 보여 주세요."
        action_layout = "ticket-actions" if meal_button else "ticket-actions single-step"
        title = "도착이 완료되었습니다!" if arrived else "행사 참가권"
        guest_section = ""
        if guest:
            guest_id = guest["id"]
            guest_proof = signature(f"onsite:{token}:guest:{guest_id}")
            guest_arrived = bool(guest["arrived_at"])
            guest_prompt = ""
            if review and not guest_arrived:
                content = staff_prompt(path, guest, f"onsite:{token}:guest:{guest_id}", guest_id)
                guest_prompt = f'<dialog aria-label="동반 이용인 현장 담당자 확인">{content}</dialog>'
            guest_meal = ""
            if guest["meal_eligible"]:
                disabled = " disabled" if not guest_arrived or guest["meal_at"] else ""
                label = "도시락 수령 완료" if guest["meal_at"] else "도시락 수령 확인"
                guest_meal = f'<button name="step" value="meal"{disabled}>{label}</button>'
            guest_section = f"""<section><h2>동반 이용인 · {escape(guest["name"])}님</h2>
                <form action="{path}" method="post" class="ticket-actions">
                <input type="hidden" name="guest" value="{guest_id}">
                <input type="hidden" name="proof" value="{guest_proof}">
                <button name="step" value="arrive"{" disabled" if before_open or guest_arrived else ""}>
                {"참여 확인 완료" if guest_arrived else "참여 확인"}</button>{guest_meal}</form>{guest_prompt}
                <p>{("도시락 수령 · " + kst(guest["meal_at"])) if guest["meal_at"] else "도시락 미수령" if guest["meal_eligible"] else "도시락 미대상"}</p></section>"""
        self.render(title, f"""
            <dl class="ticket-details">
              <div><dt>참가자</dt><dd>{escape(row['name'])}님</dd></div>
              <div><dt>휴대전화 끝 4자리</dt><dd class="ticket-code">{escape(row['phone'][-4:])}</dd></div>
              <div><dt>참가권 번호</dt><dd class="ticket-code">{escape(row['ticket'])}</dd></div>
            </dl>
            <form action="{path}" method="post" class="{action_layout}">
              <input type="hidden" name="proof" value="{signature('onsite:' + token)}">
              <button name="step" value="arrive"{check_disabled}>{check_label}</button>
              {meal_button}
            </form>
            {prompt}<p class="ticket-next">{next_step}</p>
            <dl class="ticket-results">
              <div><dt>참여 확인</dt><dd>{kst(row['arrived_at'])}</dd></div>
              {meal_result}
            </dl>{guest_section}
        """, layout="ticket", invitation=True)

    def submit_ticket(self, path):
        token = self.ticket_token(path)
        if token is None:
            self.respond(404)
            return
        try:
            form = self.urlencoded_form()
        except ValueError:
            self.respond(400)
            return
        step = form.get("step", [""])[0]
        if not step:
            self.respond(303, headers={"Location": path})
            return
        proof = form.get("proof", [""])[0]
        if step not in ("arrive", "staff-arrive", "meal"):
            self.respond(400)
            return
        guest_id = form.get("guest", [""])[0]
        if guest_id and not re.fullmatch(r"[1-9][0-9]{0,17}", guest_id):
            self.respond(400)
            return
        proof_key = f"onsite:{token}:guest:{guest_id}" if guest_id else "onsite:" + token
        if step == "staff-arrive":
            proof_key += ":staff"
        if not hmac.compare_digest(proof.encode(), signature(proof_key).encode()):
            self.render("참가권을 다시 열어 주세요", f'<p>이 화면의 확인 요청이 만료되었습니다.</p><a href="{path}">최신 참가권 열기</a>', 403, layout="ticket")
            return
        with database() as db:
            row = db.execute("""SELECT id,name,arrived_at,companion_id FROM applications
                WHERE confirmation_token=? AND canceled_at IS NULL""", (token,)).fetchone()
            if guest_id and row:
                row = db.execute("""SELECT id,name,arrived_at FROM applications WHERE id=? AND id=?
                    AND category='복지관 이용인' AND canceled_at IS NULL""", (guest_id, row["companion_id"])).fetchone()
        now = datetime.now(KST)
        if row and (step == "meal" or ticket_checkin_open(now)):
            # A stale page or browser without dialog support still needs the second tap.
            if step == "arrive" and needs_staff_confirmation(now) and not row["arrived_at"]:
                self.render("참여 확인 전 안내", staff_prompt(path, row, proof_key, guest_id), layout="ticket")
                return
            record_on_site("meal" if step == "meal" else "arrive", row["id"], companion_ticket=token if guest_id else None,
                           source="동반 참가권" if guest_id else "참가권")
        self.respond(303, headers={"Location": path + "#personal-ticket"})

    def on_site_action(self, action, form):
        person_id = form.get("id", [""])[0]
        if not re.fullmatch(r"[0-9]{1,18}", person_id):
            self.respond(400)
            return
        if action == "ticket-link":
            with database() as db:
                path = ticket_path(db, int(person_id))
            if path is None:
                self.respond(404)
                return
            self.respond(303, headers={"Location": path})
        elif action == "mark-ticket-failed":
            result = mark_ticket_failed(int(person_id))
            if result:
                self.messages_redirect(event=f"ticket-reconciled-{result}")
            else:
                self.messages_redirect(event="ticket-state-changed")
        else:
            expected = form.get("snapshot", [""])[0] if action == "send-arrival" else None
            changed = record_on_site(action, int(person_id), expected=expected)
            if action in ("arrive", "meal", "cancel-arrival", "cancel-meal", "withdraw", "restore-participation"):
                query = urlencode({"event": action if changed else "state-changed", "open": person_id,
                                   "q": form.get("q", [""])[0][:80]})
                self.respond(303, headers={"Location": f"/admin?{query}#person-{person_id}"})
                return
            redirect = self.messages_redirect if action == "send-arrival" else self.admin_redirect
            redirect(event=action if changed else "state-changed")

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/":
            self.respond(302, headers={"Location": "/admin"})
        elif path in ("/event", "/event/"):
            self.respond(200, EVENT_PAGE, "text/html; charset=utf-8")
        elif path == "/healthz":
            with database() as db:
                db.execute("SELECT 1 FROM applications LIMIT 1").fetchone()
            self.respond(200, b"ok\n")
        elif path.startswith(("/confirm/", "/arrival/")):
            self.confirmation(path)
        elif path == "/admin/login":
            if ADMIN_PASSWORD:
                self.show_login()
            else:
                self.authenticated()
        elif path == "/admin":
            if not self.authenticated():
                return
            query = parse_qs(parsed.query)
            if query.get("registered") == ["1"]:
                self.show_admin("참가자를 등록했습니다.")
            elif all(re.fullmatch(r"[0-9]{1,8}", query.get(k, [""])[0]) for k in ("imported", "updated", "duplicates")):
                self.show_admin(f"엑셀 등록 {query['imported'][0]}명 · 정보 업데이트 {query['updated'][0]}명 · 중복 제외 {query['duplicates'][0]}명")
            else:
                notice = {
                    "withdraw": "행사 참여를 취소했습니다.",
                    "restore-participation": "행사 참여를 복원했습니다.",
                    "cancel-arrival": "참여 확인을 취소했습니다.",
                    "arrive": "참여 확인을 완료했습니다.",
                    "meal": "도시락 수령을 확인했습니다.",
                    "cancel-meal": "도시락 수령 확인을 취소했습니다.",
                    "deleted": "명단에서 참가자를 영구 삭제했습니다.",
                    "affiliation-added": "기존 참가자에게 소속을 추가했습니다. 도시락과 접수 기록은 유지됩니다.",
                    "participant-updated": "참가자 정보를 저장했습니다.",
                    "state-changed": "상태가 이미 바뀌었거나 이전 단계가 완료되지 않았습니다.",
                }.get(query.get("event", [""])[0], "")
                self.show_admin(notice, search=query.get("q", [""])[0][:80].strip().casefold(),
                                attendance=query.get("attendance", [""])[0])
        elif path == "/admin/checkins":
            if self.authenticated():
                self.show_checkins()
        elif path in ("/admin/raffle/screen", "/admin/raffle/state"):
            if self.authenticated():
                demo = parse_qs(parsed.query).get("mode") == ["demo"]
                if path.endswith("/state"):
                    self.raffle_state(demo)
                else:
                    self.raffle_screen(demo)
        elif path == "/admin/raffle":
            if self.authenticated():
                query = parse_qs(parsed.query)
                self.show_raffle(query.get("result", [""])[0], query.get("reveal", [""])[0], query.get("mode") == ["demo"])
        elif path == "/admin/messages":
            if self.authenticated():
                query = parse_qs(parsed.query)
                notice = {
                    "cancel": "전체 예약을 취소했습니다. 선택 예약은 유지됩니다.",
                    "cancel-selected": "선택 예약 한 건을 취소했습니다. 전체 예약은 유지됩니다.",
                    "save": "전체 예약을 저장했습니다.",
                    "save-selected": "선택 예약을 저장했습니다.",
                    "template-saved": "템플릿 설정을 저장했습니다.",
                    "send-arrival": "도착 알림톡을 발송 대기열에 추가했습니다.",
                    "ticket-reconciled-failed": "발송 실패로 정리했습니다. 다시 보내려면 참가권 발송을 누르세요.",
                    "ticket-reconciled-confirmed": "솔라피가 수신 성공을 확인해 성공 상태로 반영했습니다.",
                    "delivery-reset": "한 명의 발송 기록을 발송 전으로 변경했습니다. 메시지를 새로 발송하지 않았습니다.",
                    "reset-changed": "발송 상태가 변경되었습니다. 현재 기록을 다시 확인해 주세요.",
                    "bulk-changed": "발송 대상이 변경되었습니다. 현재 인원을 확인하고 다시 발송해 주세요.",
                    "ticket-not-queued": "발송 대기열에 추가하지 않았습니다. 수신 상태, 1분 대기 여부 또는 솔라피 연결을 확인해 주세요.",
                    "ticket-state-changed": "수신 상태가 이미 바뀌었거나 발송 대기 시간이 지나지 않았습니다.",
                    "state-changed": "상태가 이미 바뀌었거나 이전 단계가 완료되지 않았습니다.",
                }.get(query.get("event", [""])[0], "")
                queued = query.get("queued", [""])[0]
                if re.fullmatch(r"[0-9]{1,8}", queued):
                    notice = f"{queued}명을 발송 대기열에 추가했습니다."
                reset = query.get("reset", [""])[0]
                if re.fullmatch(r"[0-9]{1,8}", reset):
                    notice = f"참가권 알림톡 {reset}건을 발송 전으로 초기화했습니다."
                stage = query.get("stage", [""])[0]
                if stage == "ticket-log":
                    self.show_ticket_log()
                    return
                if stage == "schedules":
                    self.show_schedules(notice)
                    return
                if stage in STAGES:
                    self.show_notices(stage, notice)
                    return
                self.show_messages(notice, search=query.get("q", [""])[0][:80].strip().casefold())
        elif path == "/admin/participants/detail":
            if self.authenticated():
                self.respond(302, headers={"Location": "/admin"})
        elif path == "/admin/test-alimtalk":
            if self.authenticated():
                self.test_result(parse_qs(parsed.query))
        elif path == "/admin/participants/edit":
            if self.authenticated():
                person_id = parse_qs(parsed.query).get("id", [""])[0]
                origin = parse_qs(parsed.query).get("from")
                self.participant_edit(person_id, from_receipt=origin == ["receipt"], from_reminder=origin == ["reminder"])
        elif path == "/admin/participants/delete":
            if self.authenticated():
                self.delete_participant(parse_qs(parsed.query).get("id", [""])[0])
        elif path == "/admin/roster.xlsx":
            if self.authenticated():
                with database() as db:
                    rows = db.execute("SELECT * FROM applications ORDER BY created_at, id").fetchall()
                    now = datetime.now(KST)
                filename = now.strftime("event-roster-%Y%m%d-%H%M.xlsx")
                self.respond(200, roster_report(rows, now), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             {"Content-Disposition": f'attachment; filename="{filename}"'})
        elif path == "/admin/template.xlsx":
            if self.authenticated():
                self.respond(200, roster_template(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             {"Content-Disposition": 'attachment; filename="participants.xlsx"'})
        elif path in ("/style.css", "/live.js", "/venue.js", "/raffle.js", "/raffle-drum.mp3", "/night.webp", "/invitation.webp", "/venue-map.svg", "/venue-map.webp"):
            mime = {
                "/style.css": "text/css; charset=utf-8",
                "/raffle-drum.mp3": "audio/mpeg",
                "/raffle.js": "text/javascript; charset=utf-8",
                "/venue.js": "text/javascript; charset=utf-8",
                "/live.js": "text/javascript; charset=utf-8",
                "/night.webp": "image/webp",
                "/venue-map.webp": "image/webp",
                "/venue-map.svg": "image/svg+xml",
                "/invitation.webp": "image/webp",
            }[path]
            self.respond(200, (ROOT / path[1:]).read_bytes(), mime)
        else:
            self.respond(404)

    def form_body(self, limit):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= limit:
            raise ValueError
        return self.rfile.read(size)

    def import_roster(self):
        try:
            if self.headers.get_content_type() != "multipart/form-data":
                raise ValueError
            payload = self.form_body(MAX_UPLOAD + 8192)
            content_type = self.headers.get("Content-Type", "").encode("ascii")
            if b"\r" in content_type or b"\n" in content_type:
                raise ValueError
            message = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + content_type + b"\r\n\r\n" + payload
            )
            fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
            token = fields["csrf"].get_payload(decode=True) or b""
            if not hmac.compare_digest(token, csrf.encode()):
                self.respond(403)
                return
            file = fields["roster"]
            update_existing = "update_existing" in fields and fields["update_existing"].get_payload(decode=True) == b"yes"
            if not (file.get_filename() or "").lower().endswith(".xlsx"):
                raise ValueError
        except (KeyError, ValueError):
            self.show_admin("2MB 이하의 .xlsx 파일을 선택해 주세요.", 400)
            return
        try:
            entries, duplicates, legacy = read_roster(file.get_payload(decode=True))
            if update_existing and legacy:
                raise ValueError("기존 정보를 업데이트하려면 구분과 도시락 수령 대상이 있는 새 양식을 사용해 주세요.")
        except ValueError as error:
            self.show_admin(str(error), 400)
            return
        except Exception as error:
            logging.info("Could not read Excel roster (%s)", type(error).__name__)
            self.show_admin("엑셀 파일을 읽을 수 없습니다. 양식에 다시 저장해 주세요.", 400)
            return
        try:
            inserted, updated, skipped = import_participants(entries, update_existing, count_duplicates=True)
        except ValueError as error:
            self.show_admin(str(error), 400)
            return
        self.admin_redirect(imported=inserted, updated=updated, duplicates=duplicates + skipped)

    def urlencoded_form(self):
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise ValueError
        schedule = urlsplit(self.path).path in ("/admin/schedule-reminder", "/admin/schedule-ticket")
        return parse_qs(self.form_body(512000 if schedule else 4096).decode(), max_num_fields=6000 if schedule else 12,
                        keep_blank_values=urlsplit(self.path).path == "/admin/participants/edit")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith(("/confirm/", "/arrival/")):
            self.submit_ticket(path)
            return
        action = path.removeprefix("/admin/")
        on_site = ("arrive", "meal", "ticket-link", "cancel-arrival", "cancel-meal", "send-arrival", "withdraw", "restore-participation", "mark-ticket-failed")
        if not path.startswith("/admin/") or action not in ("login", "logout", "participants", "participants/edit", "participants/delete", "import", "send", "send-all", "send-notices", "notice-template", "schedule-reminder", "schedule-ticket", "reset-delivery", "reset-ticket-history", "test-alimtalk", "raffle", *on_site):
            self.respond(404)
            return
        if path != "/admin/login" and not self.authenticated():
            return
        if path == "/admin/import":
            self.import_roster()
            return
        try:
            form = self.urlencoded_form()
        except (ValueError, UnicodeError):
            self.respond(400)
            return
        if not hmac.compare_digest(form.get("csrf", [""])[0].encode(), csrf.encode()):
            self.respond(403)
        elif path == "/admin/login":
            if not ADMIN_PASSWORD:
                self.authenticated()
            elif hmac.compare_digest(form.get("password", [""])[0].encode(), ADMIN_PASSWORD.encode()):
                value = f"{int(time.time()) + SESSION_TTL}-{secrets.token_urlsafe(24)}"
                cookie = self.session_cookie(f"{value}.{signature(value)}", SESSION_TTL)
                self.respond(303, headers={"Location": "/admin", "Set-Cookie": cookie})
            else:
                time.sleep(0.5)
                self.show_login("비밀번호를 확인해 주세요.", 401)
        elif path == "/admin/logout":
            self.respond(303, headers={"Location": "/admin/login", "Set-Cookie": self.session_cookie("", 0)})
        elif path == "/admin/participants":
            try:
                identity = participant(form.get("name", [""])[0], form.get("phone", [""])[0], phone_optional=True)
                options = participant_options(" / ".join(form.get("category", [])), form.get("meal_eligible", [""])[0])
                entry = (*identity, *options)
            except ValueError as error:
                self.show_admin(str(error), 400)
                return
            inserted, updated = import_participants([entry])
            if inserted:
                self.admin_redirect(registered=1)
            elif updated:
                self.admin_redirect(event="affiliation-added")
            else:
                self.show_admin("같은 이름과 휴대전화 번호로 이미 등록된 참가자입니다.", 409)
        elif action == "test-alimtalk":
            self.test_send(form)
        elif action == "participants/delete":
            self.delete_participant(form.get("id", [""])[0], form)
        elif action == "participants/edit":
            self.participant_edit(form.get("id", [""])[0], form, form.get("from") == ["receipt"], form.get("from") == ["reminder"])
        elif action in on_site:
            self.on_site_action(action, form)
        elif action == "reset-ticket-history":
            if form.get("confirm") != ["yes"]:
                self.show_messages("초기화 대상을 확인해 주세요.", 400)
                return
            count = reset_ticket_history(form.get("snapshot", [""])[0])
            if count is None:
                self.messages_redirect(event="reset-changed")
            else:
                self.messages_redirect(reset=count)
        elif action == "raffle":
            mode = form.get("mode", [""])[0]
            demo = mode == "demo"
            operation = form.get("operation", ["draw"])[0]
            number = form.get("round", [""])[0]
            if mode not in ("demo", "live") or form.get("mode") != [mode]:
                self.respond(400)
                return
            epoch = form.get("epoch", [""])[0]
            if not re.fullmatch(r"[1-9][0-9]{0,17}", number) or not epoch.isdecimal():
                self.respond(400)
                return
            if operation in ("auto", "start"):
                result = draw_winner(int(number), demo, epoch, "auto")
            elif operation in ("reset", "pass"):
                table = "demo_winners" if demo else "raffle_winners"
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM raffle_sessions WHERE mode=?", (mode,)).fetchone()
                    if epoch != str(current["epoch"]) or raffle_busy(current):
                        result = "already-drawn"
                    elif operation == "pass":
                        db.execute(f"UPDATE {table} SET passed=1 WHERE round=?", (int(number),))
                        result = "passed"
                    elif form.get("confirm") != ["yes"]:
                        self.respond(400)
                        return
                    elif int(number) != db.execute(f"SELECT COALESCE(MAX(round),0)+1 FROM {table}").fetchone()[0]:
                        result = "already-drawn"
                    else:
                        db.execute(f"DELETE FROM {table}")
                        db.execute("UPDATE raffle_sessions SET epoch=epoch+1,rolling=0,stopped_ms=0,start_ms=0 WHERE mode=?", (mode,))
                        result, number = "reset", ""
            else:
                self.respond(400)
                return
            self.respond(303, headers={"Location": "/admin/raffle?" + urlencode({"result": result, "reveal": number, "mode": mode})})
        elif action == "notice-template":
            stage = form.get("stage", [""])[0]
            if stage not in STAGES:
                self.respond(400)
                return
            try:
                setting = form.get("setting", [stage])[0]
                if setting not in (stage, stage + "_solo", stage + "_paired"):
                    raise ValueError("템플릿 종류를 확인해 주세요.")
                save_notice_template(form.get("account", [""])[0], setting, form.get("template", [""])[0].strip())
            except ValueError as error:
                self.show_notices(stage, str(error))
                return
            self.messages_redirect(stage=stage, event="template-saved")
        elif action == "reset-delivery":
            stage = form.get("stage", [""])[0]
            if form.get("confirm") != ["yes"] or stage not in ("ticket", *STAGES):
                self.respond(400)
                return
            changed = reset_one_delivery(stage, form.get("id", [""])[0], form.get("snapshot", [""])[0])
            self.messages_redirect(stage=stage, q=form.get("q", [""])[0][:80],
                                   event="delivery-reset" if changed else "reset-changed")
        elif action == "schedule-ticket":
            try:
                if form.get("action") in (["save"], ["now"]) and form.get("confirm") == ["yes"]:
                    save_ticket_reservation(form.get("day", [""])[0], form.get("clock", [""])[0],
                                            form.get("recipient", []), repeat=form.get("repeat") == ["yes"],
                                            immediate=form["action"] == ["now"], from_form=True)
                elif form.get("action") == ["cancel"]:
                    cancel_ticket_reservation(form.get("batch", [""])[0], form.get("target", [""])[0])
                else:
                    raise ValueError("초대장 발송 예약 내용을 확인하세요.")
            except ValueError as error:
                self.show_ticket_log(str(error))
                return
            self.messages_redirect(stage="ticket-log")
        elif action == "schedule-reminder":
            operation = form.get("action", [""])[0]
            version = form.get("version", [""])[0]
            day, clock = form.get("day", [""])[0], form.get("clock", [""])[0]
            try:
                if form.get("action") != [operation] or (operation in ("save", "save-selected") and form.get("confirm") != ["yes"]):
                    raise ValueError("예약 발송 대상을 확인해 주세요.")
                if operation == "save-selected":
                    save_selected_reminder(day, clock, form.get("recipient", []))
                elif operation == "cancel-selected":
                    cancel_selected_reminder(version)
                elif operation in ("save", "cancel") and "recipient" not in form:
                    change_reminder_schedule(clock, version, operation == "cancel", day=day)
                else:
                    raise ValueError("예약 발송 방식을 확인해 주세요.")
            except ValueError as error:
                if operation in ("cancel", "cancel-selected"):
                    self.show_schedules(str(error))
                else:
                    self.show_notices("reminder", str(error))
                return
            self.messages_redirect(stage="schedules", event=operation)
        elif action == "send-notices":
            stage = form.get("stage", [""])[0]
            if stage not in STAGES:
                self.respond(400)
                return
            person_id = form.get("id", [""])[0]
            if not person_id and form.get("confirm") != ["yes"]:
                self.show_notices(stage, "발송 대상과 인원을 먼저 확인해 주세요.")
                return
            count = queue_notices(stage, form.get("snapshot", [""])[0], person_id)
            if count is None:
                self.messages_redirect(stage=stage, event="bulk-changed")
            else:
                self.messages_redirect(stage=stage, queued=count)
        elif path == "/admin/send-all":
            if form.get("confirm") != ["yes"]:
                self.show_messages("일괄 발송 대상을 확인해 주세요.", 400)
                return
            through_id = form.get("through_id", [""])[0]
            if not re.fullmatch(r"[0-9]{1,18}", through_id):
                self.respond(400)
                return
            queued = queue_tickets(through_id=int(through_id), expected=form.get("snapshot", [""])[0])
            if queued is None:
                self.messages_redirect(event="bulk-changed")
            else:
                self.messages_redirect(queued=queued)
        else:
            application_id = form.get("id", [""])[0]
            if not re.fullmatch(r"[0-9]{1,18}", application_id):
                self.respond(400)
                return
            if queue_single_ticket(int(application_id), form.get("snapshot", [""])[0]):
                self.messages_redirect(queued=1)
            else:
                self.messages_redirect(event="ticket-not-queued")


def main():
    global sender
    os.umask(0o077)
    init_database()
    with database() as db:
        for row in db.execute("SELECT * FROM raffle_sessions WHERE rolling>0 AND start_ms>0"):
            schedule_draw(row["mode"] == "demo", str(row["epoch"]), row["rolling"], row["start_ms"])
        for row in db.execute("SELECT * FROM notice_templates"):
            apply_notice_template(row["account"], row["stage"], row["template"])
    stop = threading.Event()
    if any(providers.values()) or any(all(solapi_credentials(template_prefix(a))) for a in account_labels):
        sender = threading.Thread(target=send_tickets, args=(stop,), daemon=True)
        sender.start()
        threading.Thread(target=poll_results, args=(stop,), daemon=True).start()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "3000"))
    with ThreadingHTTPServer((host, port), App) as server:
        print(f"Listening on {host}:{port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            send_ready.set()


if __name__ == "__main__":
    main()
