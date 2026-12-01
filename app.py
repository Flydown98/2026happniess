import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from roster import MAX_UPLOAD, participant, read_roster, roster_template
from solapi import Solapi

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("DB_PATH", ROOT / "data" / "applications.sqlite3"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SOLAPI_ENV = ("SOLAPI_API_KEY", "SOLAPI_API_SECRET", "SOLAPI_SENDER", "SOLAPI_PFID", "SOLAPI_TEMPLATE_ID")
VALUES = [os.environ.get(name, "") for name in SOLAPI_ENV]
railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
provider = Solapi(*VALUES) if all(VALUES) else None
session_key = secrets.token_bytes(32)
SESSION_TTL = 8 * 60 * 60
send_ready = threading.Event()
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
        columns = {row["name"] for row in db.execute("PRAGMA table_info(applications)")}
        for column in ("confirmation_token", "completed_at"):
            if column not in columns:
                db.execute(f"ALTER TABLE applications ADD COLUMN {column} TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS application_confirmation ON applications(confirmation_token)")
        db.execute("UPDATE applications SET status = 'unknown' WHERE status = 'sending'")


def insert_participants(entries):
    with database() as db:
        return db.executemany("""
            INSERT INTO applications (name, phone, ticket) VALUES (?, ?, ?)
            ON CONFLICT(phone) DO NOTHING
        """, ((name, phone, secrets.token_hex(8).upper()) for name, phone in entries)).rowcount


def queue_tickets(application_id=None, through_id=None):
    with database() as db:
        if application_id is None:
            count = db.execute(
                "UPDATE applications SET status = 'queued' WHERE status = 'new' AND id <= ?",
                (through_id,),
            ).rowcount
        else:
            count = db.execute("""
                UPDATE applications SET status = 'queued'
                WHERE id = ? AND completed_at IS NULL
                  AND (status IN ('new', 'failed') OR (status = 'confirmed' AND confirmation_token IS NULL))
            """, (application_id,)).rowcount
    send_ready.set()
    return count


def issue_next_ticket():
    with database() as db:
        row = db.execute("""
            UPDATE applications SET status = 'sending', confirmation_token = COALESCE(confirmation_token, ?)
            WHERE id = (SELECT id FROM applications WHERE status = 'queued' ORDER BY id LIMIT 1)
            RETURNING *
        """, (secrets.token_urlsafe(32),)).fetchone()
    if row is None:
        return False
    try:
        status, reference, code = provider.send(row)
    except Exception as error:
        logging.warning("Solapi send outcome unknown (%s)", type(error).__name__)
        status, reference, code = "unknown", None, None
    with database() as db:
        db.execute("""
            UPDATE applications SET status = ?, reference = ?, code = ?
            WHERE id = ? AND status = 'sending'
        """, (status, reference, code, row["id"]))
    return True


def send_tickets(stop):
    while not stop.is_set():
        try:
            if issue_next_ticket():
                stop.wait(0.5)
                continue
        except sqlite3.Error:
            logging.exception("Could not process the ticket queue")
        send_ready.wait(5)
        send_ready.clear()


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
        try:
            refresh_results()
        except sqlite3.Error:
            logging.exception("Could not refresh delivery statuses")
        stop.wait(15)


def signature(value):
    return hmac.digest(session_key, value.encode(), "sha256").hex()


def kst(value):
    if not value:
        return "—"
    utc = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    return utc.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


class App(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        path = urlsplit(self.path).path
        if path.startswith("/confirm/"):
            path = "/confirm/[redacted]"
        self.log_message("%s %s %s", self.command, path, code)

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
        self.send_header("Referrer-Policy", "no-referrer")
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
          <label>비밀번호<input type="password" name="password" autocomplete="current-password" required autofocus></label>
          <button>로그인</button>{feedback}
        </form>""", status)

    def admin_redirect(self, **query):
        self.respond(303, headers={"Location": "/admin?" + urlencode(query)})

    def show_admin(self, notice="", status=200):
        with database() as db:
            rows = db.execute("SELECT * FROM applications ORDER BY id DESC").fetchall()
        records = []
        for row in rows:
            action = ""
            legacy = row["status"] == "confirmed" and row["confirmation_token"] is None
            if provider and not row["completed_at"] and (row["status"] in ("new", "failed") or legacy):
                button = {"new": "참가권 발송", "failed": "다시 발송"}.get(row["status"], "확인 링크 발송")
                action = f"""<form action="/admin/send" method="post">
                    <input type="hidden" name="csrf" value="{csrf}">
                    <input type="hidden" name="id" value="{row['id']}"><button>{button}</button></form>"""
            complete = '<span class="status confirmed">참가 완료</span>' if row["completed_at"] else "확인 전"
            records.append(f"""<tr><td>{escape(row['name'])}</td><td>{escape(row['phone'])}</td>
                <td>{escape(row['ticket'])}</td><td><span class="status {row['status']}">{labels[row['status']]}</span></td>
                <td>{complete}</td><td>{kst(row['completed_at'])}</td>
                <td>{escape(row['code'] or '') or '—'}</td><td>{action}</td></tr>""")
        completed = sum(bool(row["completed_at"]) for row in rows)
        unsent = sum(row["status"] == "new" for row in rows)
        queued = sum(row["status"] in ("queued", "sending") for row in rows)
        bulk = ""
        if provider and unsent:
            bulk = f"""<form action="/admin/send-all" method="post" class="application">
              <input type="hidden" name="csrf" value="{csrf}">
              <input type="hidden" name="through_id" value="{rows[0]['id']}">
              <p>발송 전 {unsent}명에게 참가권을 보냅니다.</p>
              <label class="check"><input type="checkbox" name="confirm" value="yes" required> 발송 대상과 템플릿을 확인했습니다.</label>
              <button>{unsent}명에게 일괄 발송</button>
            </form>"""
        provider_notice = "" if provider else "<p role='status'>솔라피 설정을 완료하면 참가권을 보낼 수 있습니다.</p>"
        feedback = f'<p role="{"alert" if status >= 400 else "status"}">{escape(notice)}</p>' if notice else ""
        contents = "".join(records) or '<tr><td colspan="8">등록된 참가자가 없습니다.</td></tr>'
        self.render("참가자 관리", f"""
        <div class="toolbar">
          <p>전체 {len(rows)}명 · 참가 완료 {completed}명 · 발송 대기 {queued}명</p>
          <form action="/admin/logout" method="post"><input type="hidden" name="csrf" value="{csrf}"><button>로그아웃</button></form>
        </div>
        {feedback}{provider_notice}
        <div class="forms">
          <form action="/admin/import" method="post" enctype="multipart/form-data" class="application">
            <input type="hidden" name="csrf" value="{csrf}">
            <label>엑셀 명단 파일 <input type="file" name="roster" accept=".xlsx" required></label>
            <a href="/admin/template.xlsx">엑셀 양식 내려받기</a>
            <button>엑셀 명단 등록</button>
          </form>
          <form action="/admin/participants" method="post" class="application">
            <input type="hidden" name="csrf" value="{csrf}">
            <label>이름<input name="name" maxlength="50" required></label>
            <label>휴대전화 번호<input name="phone" type="tel" maxlength="20" placeholder="010-1234-5678" required></label>
            <button>한 명 등록</button>
          </form>
          {bulk}
        </div>
        <div class="toolbar"><h2>참가자 명단</h2><a href="/admin">새로고침</a></div>
        <div class="table-wrap"><table><thead><tr><th>이름</th><th>휴대전화</th>
        <th>참가권 번호</th><th>발송 상태</th><th>참가 상태</th><th>완료 시각</th><th>응답 코드</th><th>발송</th>
        </tr></thead><tbody>{contents}</tbody></table></div>""", status)

    def confirmation(self, path, complete=False):
        token = path.removeprefix("/confirm/")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            self.render("참가권을 찾을 수 없습니다", "<p>알림톡에 받은 링크를 다시 확인해 주세요.</p>", 404)
            return
        with database() as db:
            if complete:
                db.execute("""
                    UPDATE applications SET completed_at = CURRENT_TIMESTAMP
                    WHERE confirmation_token = ? AND completed_at IS NULL
                """, (token,))
            row = db.execute("SELECT completed_at FROM applications WHERE confirmation_token = ?", (token,)).fetchone()
        if row is None:
            self.render("참가권을 찾을 수 없습니다", "<p>알림톡에 받은 링크를 다시 확인해 주세요.</p>", 404)
        elif row["completed_at"]:
            self.render("참가 완료", "<p>참가 확인이 완료되었습니다.</p>")
        else:
            self.render("참가 확인", f"""
              <p>아래 버튼을 누르면 참가 확인이 완료됩니다.</p>
              <form action="{path}" method="post"><button>참가 확인</button></form>
            """)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/":
            self.respond(302, headers={"Location": "/admin"})
        elif path == "/healthz":
            with database() as db:
                db.execute("SELECT 1 FROM applications LIMIT 1").fetchone()
            self.respond(200, b"ok\n")
        elif path.startswith("/confirm/"):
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
            elif all(re.fullmatch(r"[0-9]{1,8}", query.get(k, [""])[0]) for k in ("imported", "duplicates")):
                self.show_admin(f"엑셀 등록 {query['imported'][0]}명 · 중복 제외 {query['duplicates'][0]}명")
            elif re.fullmatch(r"[0-9]{1,8}", query.get("queued", [""])[0]):
                self.show_admin(f"{query['queued'][0]}명을 발송 대기열에 추가했습니다.")
            else:
                self.show_admin()
        elif path == "/admin/template.xlsx":
            if self.authenticated():
                self.respond(200, roster_template(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             {"Content-Disposition": 'attachment; filename="participants.xlsx"'})
        elif path == "/style.css":
            self.respond(200, (ROOT / "style.css").read_bytes(), "text/css; charset=utf-8")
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
            if not (file.get_filename() or "").lower().endswith(".xlsx"):
                raise ValueError
        except (KeyError, ValueError):
            self.show_admin("2MB 이하의 .xlsx 파일을 선택해 주세요.", 400)
            return
        try:
            entries, duplicates = read_roster(file.get_payload(decode=True))
        except ValueError as error:
            self.show_admin(str(error), 400)
            return
        except Exception as error:
            logging.info("Could not read Excel roster (%s)", type(error).__name__)
            self.show_admin("엑셀 파일을 읽을 수 없습니다. 양식에 다시 저장해 주세요.", 400)
            return
        inserted = insert_participants(entries)
        self.admin_redirect(imported=inserted, duplicates=duplicates + len(entries) - inserted)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith("/confirm/"):
            self.confirmation(path, complete=True)
            return
        if path not in ("/admin/login", "/admin/logout", "/admin/participants", "/admin/import", "/admin/send", "/admin/send-all"):
            self.respond(404)
            return
        if path != "/admin/login" and not self.authenticated():
            return
        if path == "/admin/import":
            self.import_roster()
            return
        try:
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            form = parse_qs(self.form_body(4096).decode(), max_num_fields=5)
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
                entry = participant(form.get("name", [""])[0], form.get("phone", [""])[0])
            except ValueError as error:
                self.show_admin(str(error), 400)
                return
            if insert_participants([entry]):
                self.admin_redirect(registered=1)
            else:
                self.show_admin("이미 등록된 휴대전화 번호입니다.", 409)
        elif not provider:
            self.respond(503)
        elif path == "/admin/send-all":
            if form.get("confirm") != ["yes"]:
                self.show_admin("일괄 발송 대상을 확인해 주세요.", 400)
                return
            through_id = form.get("through_id", [""])[0]
            if not re.fullmatch(r"[0-9]{1,18}", through_id):
                self.respond(400)
                return
            self.admin_redirect(queued=queue_tickets(through_id=int(through_id)))
        else:
            application_id = form.get("id", [""])[0]
            if not re.fullmatch(r"[0-9]{1,18}", application_id):
                self.respond(400)
                return
            self.admin_redirect(queued=queue_tickets(int(application_id)))


def main():
    os.umask(0o077)
    init_database()
    stop = threading.Event()
    if provider:
        threading.Thread(target=send_tickets, args=(stop,), daemon=True).start()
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
