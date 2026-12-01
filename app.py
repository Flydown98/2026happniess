import base64
import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from solapi import Solapi

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("DB_PATH", ROOT / "data" / "applications.sqlite3"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SOLAPI_ENV = ("SOLAPI_API_KEY", "SOLAPI_API_SECRET", "SOLAPI_SENDER", "SOLAPI_PFID", "SOLAPI_TEMPLATE_ID")
VALUES = [os.environ.get(name, "") for name in SOLAPI_ENV]
provider = Solapi(*VALUES) if all(VALUES) else None
csrf = secrets.token_urlsafe(32)
labels = {
    "new": "발송 전", "sending": "발송 요청 중", "pending": "알림톡 결과 대기",
    "confirmed": "참가 확정", "failed": "발송 실패", "unknown": "발송 결과 확인 필요",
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


def init_database():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with database() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL UNIQUE,
                ticket TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'new',
                reference TEXT,
                code TEXT,
                confirmed_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("UPDATE applications SET status = 'unknown' WHERE status = 'sending'")


def issue_ticket(application_id):
    with database() as db:
        row = db.execute("""
            UPDATE applications SET status = 'sending'
            WHERE id = ? AND status IN ('new', 'failed')
            RETURNING *
        """, (application_id,)).fetchone()
    if row is None:
        return
    try:
        status, reference, code = provider.send(row)
    except Exception as error:
        logging.warning("Solapi send outcome unknown (%s)", type(error).__name__)
        status, reference, code = "unknown", None, None
    with database() as db:
        db.execute("""
            UPDATE applications SET status = ?, reference = ?, code = ?
            WHERE id = ? AND status = 'sending'
        """, (status, reference, code, application_id))


def refresh_results():
    with database() as db:
        pending = db.execute("SELECT id, reference FROM applications WHERE status = 'pending'").fetchall()
    for row in pending:
        try:
            status, code = provider.status(row["reference"])
        except Exception as error:
            logging.warning("Solapi status check failed (%s)", type(error).__name__)
            continue
        if status:
            with database() as db:
                db.execute("""
                    UPDATE applications
                    SET status = ?, code = ?,
                        confirmed_at = CASE WHEN ? = 'confirmed' THEN CURRENT_TIMESTAMP END
                    WHERE id = ? AND status = 'pending' AND reference = ?
                """, (status, code, status, row["id"], row["reference"]))


def poll_results(stop):
    while not stop.is_set():
        refresh_results()
        stop.wait(15)


class App(BaseHTTPRequestHandler):
    def render(self, title, content, status=200):
        body = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>{title} | 2026 행복</title><link rel="stylesheet" href="/style.css">
        </head><body><header><a href="/admin">2026 행복 · 관리자</a></header>
        <main><h1>{title}</h1>{content}</main></body></html>""".encode()
        self.respond(status, body, "text/html; charset=utf-8")

    def respond(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def authenticated(self):
        if not ADMIN_PASSWORD:
            self.render("관리자 설정 필요", "<p>서버에 관리자 비밀번호를 설정해 주세요.</p>", 503)
            return False
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        try:
            entered = base64.b64decode(token, validate=True) if scheme.lower() == "basic" else b""
        except ValueError:
            entered = b""
        if hmac.compare_digest(entered, f"admin:{ADMIN_PASSWORD}".encode()):
            return True
        self.respond(401, headers={"WWW-Authenticate": 'Basic realm="Event admin", charset="UTF-8"'})
        return False

    def show_admin(self, notice="", status=200):
        with database() as db:
            rows = db.execute("SELECT * FROM applications ORDER BY id DESC").fetchall()
        records = []
        for row in rows:
            action = ""
            if provider and row["status"] in ("new", "failed"):
                button = "다시 발송" if row["status"] == "failed" else "참가권 발송"
                action = f'''<form action="/admin/send" method="post">
                    <input type="hidden" name="csrf" value="{csrf}">
                    <input type="hidden" name="id" value="{row['id']}"><button>{button}</button></form>'''
            confirmed_at = "—"
            if row["confirmed_at"]:
                utc = datetime.fromisoformat(row["confirmed_at"]).replace(tzinfo=timezone.utc)
                confirmed_at = utc.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
            records.append(f"""<tr><td>{escape(row['name'])}</td><td>{escape(row['phone'])}</td>
                <td>{escape(row['ticket'])}</td><td><span class="status {row['status']}">{labels[row['status']]}</span></td>
                <td>{confirmed_at}</td>
                <td>{escape(row['code'] or '') or '—'}</td><td>{action}</td></tr>""")
        confirmed = sum(row["status"] == "confirmed" for row in rows)
        provider_notice = "" if provider else "<p role='status'>솔라피 설정을 완료하면 참가권을 보낼 수 있습니다.</p>"
        feedback = f'<p role="{"alert" if status >= 400 else "status"}">{escape(notice)}</p>' if notice else ""
        contents = "".join(records) or '<tr><td colspan="7">등록된 참가자가 없습니다.</td></tr>'
        self.render("참가자 관리", f"""
        <form action="/admin/participants" method="post" class="application">
          <input type="hidden" name="csrf" value="{csrf}">
          <label>이름<input name="name" maxlength="50" required></label>
          <label>휴대전화 번호<input name="phone" type="tel" maxlength="20" placeholder="010-1234-5678" required></label>
          <button>참가자 등록</button>
          {feedback}
        </form>
        <div class="toolbar"><p>전체 {len(rows)}명 · 참가 확정 {confirmed}명</p><a href="/admin">새로고침</a></div>
        {provider_notice}<div class="table-wrap"><table><thead><tr><th>이름</th><th>휴대전화</th>
        <th>참가권 번호</th><th>상태</th><th>확정 시각</th><th>응답 코드</th><th>발송</th>
        </tr></thead><tbody>{contents}</tbody></table></div>""", status)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.respond(302, headers={"Location": "/admin"})
        elif path == "/healthz":
            with database() as db:
                db.execute("SELECT 1 FROM applications LIMIT 1").fetchone()
            self.respond(200, b"ok\n")
        elif path == "/admin":
            if self.authenticated():
                query = parse_qs(urlsplit(self.path).query)
                notice = "참가자를 등록했습니다." if query.get("registered") == ["1"] else ""
                self.show_admin(notice)
        elif path == "/style.css":
            self.respond(200, (ROOT / "style.css").read_bytes(), "text/css; charset=utf-8")
        else:
            self.respond(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/admin/participants", "/admin/send"):
            self.respond(404)
            return
        if not self.authenticated():
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            form = parse_qs(self.rfile.read(size).decode(), max_num_fields=5)
        except (ValueError, UnicodeError):
            self.respond(400)
            return
        token = form.get("csrf", [""])[0]
        if not hmac.compare_digest(token.encode(), csrf.encode()):
            self.respond(403)
        elif path == "/admin/participants":
            self.register_participant(form)
        elif not provider:
            self.respond(503)
        else:
            application_id = form.get("id", [""])[0]
            if not re.fullmatch(r"[0-9]{1,18}", application_id):
                self.respond(400)
                return
            issue_ticket(int(application_id))
            self.respond(303, headers={"Location": "/admin"})

    def register_participant(self, form):
        name = form.get("name", [""])[0].strip()
        phone = re.sub(r"[ -]", "", form.get("phone", [""])[0])
        if not 0 < len(name) <= 50 or not re.fullmatch(r"010[0-9]{8}", phone):
            self.show_admin("이름과 올바른 휴대전화 번호를 입력해 주세요.", 400)
            return
        with database() as db:
            inserted = db.execute("""
                INSERT INTO applications (name, phone, ticket) VALUES (?, ?, ?)
                ON CONFLICT(phone) DO NOTHING
            """, (name, phone, secrets.token_hex(8).upper())).rowcount
        if inserted:
            self.respond(303, headers={"Location": "/admin?registered=1"})
        else:
            self.show_admin("이미 등록된 휴대전화 번호입니다.", 409)


def main():
    os.umask(0o077)
    init_database()
    stop = threading.Event()
    if provider:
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


if __name__ == "__main__":
    main()
