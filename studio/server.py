"""HTTP server: JSON API, static files, live updates and sign-in.

Who can get in:
  * the owner, with the password set on first visit (full access + Settings)
  * an approved Telegram chat, through its permanent link  /c/<token>
    (calendar, bookings and clients; no Settings)
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import time
import traceback
from datetime import date, timedelta
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .db import DB, SHOOT_TYPES, STATUSES
from .service import Studio
from .telegram_bot import TelegramBot

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
COOKIE = "studio_session"
YEAR = 60 * 60 * 24 * 365


# ---- config -----------------------------------------------------------------
def load_env(path: Path) -> None:
    """Minimal .env loader: KEY=value lines, # comments. Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def hash_pw(pw: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000)
    return f"{salt}${dk.hex()}"


def check_pw(pw: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, _ = stored.split("$", 1)
    return hmac.compare_digest(hash_pw(pw, salt), stored)


class App:
    def __init__(self):
        load_env(ROOT / ".env")
        data_dir = Path(os.environ.get("STUDIO_DATA_DIR") or ROOT / "data")
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = DB(data_dir / "studio.db")
        self.studio = Studio(self.db)
        self.bot = TelegramBot(self.studio)
        self.studio.bot = self.bot

        if not self.db.get_setting("secret"):
            self.db.set_setting("secret", secrets.token_hex(32))
        self.secret = self.db.get_setting("secret").encode()
        # .env values, when present, override what's saved in Settings.
        # Names are STUDIO_-prefixed so another project's variables (e.g. a different bot's
        # TELEGRAM_BOT_TOKEN on the same machine) are never picked up by accident.
        env_map = {"STUDIO_TELEGRAM_TOKEN": "telegram_token", "STUDIO_PUBLIC_URL": "public_url",
                   "STUDIO_DIGEST_TIME": "digest_time", "STUDIO_NAME": "studio_name"}
        for env, key in env_map.items():
            if os.environ.get(env):
                self.db.set_setting(key, os.environ[env])
        if os.environ.get("STUDIO_OWNER_PASSWORD") and not self.db.get_setting("owner_pw"):
            self.db.set_setting("owner_pw", hash_pw(os.environ["STUDIO_OWNER_PASSWORD"]))
        allowed = [c.strip() for c in os.environ.get("STUDIO_ALLOWED_CHATS", "").split(",") if c.strip()]
        if allowed:
            self.db.approve_chat_ids(allowed)

    # ---- sessions ------------------------------------------------------------
    def sign(self, payload: str) -> str:
        body = base64.urlsafe_b64encode(payload.encode()).decode()
        mac = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{body}.{mac}"

    def unsign(self, value: str) -> str | None:
        if not value or "." not in value:
            return None
        body, mac = value.rsplit(".", 1)
        good = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(mac, good):
            return None
        try:
            return base64.urlsafe_b64decode(body.encode()).decode()
        except Exception:
            return None

    def who(self, cookie_value: str | None) -> dict | None:
        """Returns {'role': 'owner'|'staff', 'name': ..., 'chat_id': ...} or None."""
        payload = self.unsign(cookie_value or "")
        if not payload:
            return None
        if payload.startswith("owner:"):
            # owner sessions die when the password changes (pw fingerprint is in the cookie)
            fp = hashlib.sha256(self.db.get_setting("owner_pw").encode()).hexdigest()[:12]
            if payload == f"owner:{fp}":
                return {"role": "owner", "name": self.db.get_setting("owner_name") or "Studio",
                        "worker_id": None}
            return None
        if payload.startswith("chat:"):
            chat = self.db.chat_by_token(payload[5:])
            if chat:
                worker = None
                if not chat["chat_id"].startswith("-"):
                    worker = self.db.ensure_worker_for_tg(chat["chat_id"], chat["name"])
                return {"role": "staff", "name": (worker or chat)["name"] or "Telegram user",
                        "chat_id": chat["chat_id"], "worker_id": worker["id"] if worker else None}
        return None

    def owner_cookie(self) -> str:
        fp = hashlib.sha256(self.db.get_setting("owner_pw").encode()).hexdigest()[:12]
        return self.sign(f"owner:{fp}")


def make_handler(app: App):
    db, studio, bot = app.db, app.studio, app.bot

    class Handler(BaseHTTPRequestHandler):
        server_version = "StudioCRM/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quieter console
            if "/api/events" not in (args[0] if args else ""):
                super().log_message(fmt, *args)

        # ---- helpers -----------------------------------------------------
        def _cookie(self) -> str | None:
            c = SimpleCookie(self.headers.get("Cookie") or "")
            return c[COOKIE].value if COOKIE in c else None

        def _set_cookie_header(self, value: str, max_age: int = YEAR) -> str:
            secure = "; Secure" if db.get_setting("public_url").startswith("https://") else ""
            # SameSite=None is needed inside Telegram's in-app browser on some platforms
            same = "None" if secure else "Lax"
            return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite={same}{secure}"

        def send_json(self, data, status=200, headers: dict | None = None):
            body = json.dumps(data, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def send_error_json(self, status, message):
            self.send_json({"error": message}, status)

        def body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode() or "{}")
            except json.JSONDecodeError:
                raise ValueError("Bad JSON")

        def send_file(self, path: Path):
            if not path.is_file():
                return self.send_error_json(404, "Not found")
            data = path.read_bytes()
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def send_html(self, html: str, status=200):
            data = html.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        # ---- dispatch ----------------------------------------------------
        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")

        def do_PUT(self):
            self.route("PUT")

        def do_DELETE(self):
            self.route("DELETE")

        def route(self, method: str):
            url = urlparse(self.path)
            path, qs = url.path, parse_qs(url.query)
            try:
                if not path.startswith("/api/"):
                    return self.static(method, path)
                return self.api(method, path, qs)
            except (ValueError, KeyError) as e:
                msg = str(e) if isinstance(e, ValueError) else "Not found"
                self.send_error_json(400 if isinstance(e, ValueError) else 404, msg)
            except BrokenPipeError:
                pass
            except Exception as e:
                traceback.print_exc()
                self.send_error_json(500, f"Server error: {e}")

        def static(self, method, path):
            if method != "GET":
                return self.send_error_json(405, "Method not allowed")
            m = re.fullmatch(r"/c/([A-Za-z0-9_\-]+)/?", path)
            if m:  # permanent Telegram link
                chat = db.chat_by_token(m.group(1))
                if not chat:
                    return self.send_html(LINK_DEAD, 403)
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", self._set_cookie_header(app.sign(f"chat:{m.group(1)}")))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in ("/", "/index.html"):
                return self.send_file(STATIC / "index.html")
            if path.startswith("/static/"):
                target = (STATIC / path[len("/static/"):]).resolve()
                if STATIC.resolve() not in target.parents:
                    return self.send_error_json(404, "Not found")
                return self.send_file(target)
            if path == "/favicon.ico":
                return self.send_file(STATIC / "favicon.svg")
            return self.send_error_json(404, "Not found")

        # ---- API -----------------------------------------------------------
        def api(self, method, path, qs):
            user = app.who(self._cookie())

            # -- sign-in (open) --
            if path == "/api/session" and method == "GET":
                return self.send_json({
                    "user": user, "needs_setup": not db.get_setting("owner_pw"),
                    "studio_name": db.get_setting("studio_name") or "Studio",
                })
            if path == "/api/setup" and method == "POST":
                if db.get_setting("owner_pw"):
                    return self.send_error_json(403, "Already set up")
                b = self.body()
                pw = b.get("password") or ""
                if len(pw) < 8:
                    raise ValueError("Use at least 8 characters")
                db.set_setting("owner_pw", hash_pw(pw))
                if b.get("studio_name"):
                    db.set_setting("studio_name", b["studio_name"].strip())
                return self.send_json({"ok": True}, headers={
                    "Set-Cookie": self._set_cookie_header(app.owner_cookie())})
            if path == "/api/login" and method == "POST":
                pw = self.body().get("password") or ""
                if not check_pw(pw, db.get_setting("owner_pw")):
                    time.sleep(1.0)  # slow down guessing
                    return self.send_error_json(401, "Wrong password")
                return self.send_json({"ok": True}, headers={
                    "Set-Cookie": self._set_cookie_header(app.owner_cookie())})
            if path == "/api/logout" and method == "POST":
                return self.send_json({"ok": True}, headers={
                    "Set-Cookie": self._set_cookie_header("", 0)})

            if not user:
                return self.send_error_json(401, "Please sign in")
            actor = user["name"]
            skip = user.get("chat_id")  # don't echo a staff member's own edit back to their chat

            # -- live updates --
            if path == "/api/events" and method == "GET":
                return self.events()

            if path == "/api/meta":
                return self.send_json({"statuses": STATUSES, "shoot_types": SHOOT_TYPES, "user": user})

            # -- bookings --
            if path == "/api/bookings":
                if method == "GET":
                    start = qs.get("start", [date.today().replace(day=1).isoformat()])[0]
                    end = qs.get("end", [(date.today() + timedelta(days=40)).isoformat()])[0]
                    return self.send_json(db.list_bookings(start, end))
                if method == "POST":
                    return self.send_json(studio.create_booking(self.body(), "web", actor, skip), 201)
            m = re.fullmatch(r"/api/bookings/(\d+)", path)
            if m:
                bid = int(m.group(1))
                if method == "GET":
                    b = db.get_booking(bid)
                    return self.send_json(b) if b else self.send_error_json(404, "Not found")
                if method == "PUT":
                    if not db.get_booking(bid):
                        return self.send_error_json(404, "Not found")
                    return self.send_json(studio.update_booking(bid, self.body(), "web", actor, skip))
                if method == "DELETE":
                    studio.delete_booking(bid, "web", actor, skip)
                    return self.send_json({"ok": True})
            if path == "/api/search" and method == "GET":
                return self.send_json(db.search_bookings(qs.get("q", [""])[0], 25))

            # -- clients --
            if path == "/api/clients":
                if method == "GET":
                    return self.send_json(db.list_clients())
                if method == "POST":
                    return self.send_json(studio.create_client(self.body(), "web", actor), 201)
            m = re.fullmatch(r"/api/clients/(\d+)(/bookings)?", path)
            if m:
                cid = int(m.group(1))
                if m.group(2) and method == "GET":
                    return self.send_json(db.bookings_for_client(cid))
                if method == "PUT":
                    return self.send_json(studio.update_client(cid, self.body(), "web", actor))
                if method == "DELETE":
                    studio.delete_client(cid, "web", actor)
                    return self.send_json({"ok": True})

            if path == "/api/activity" and method == "GET":
                return self.send_json(db.recent_activity(40))

            # -- team hours & mileage --
            if path.startswith("/api/workers") or path.startswith("/api/timelog") or \
                    re.fullmatch(r"/api/bookings/\d+/timelog", path):
                return self.time_api(method, path, qs, user)

            # -- owner-only settings --
            if path.startswith("/api/settings") or path.startswith("/api/telegram"):
                if user["role"] != "owner":
                    return self.send_error_json(403, "Only the studio owner can change settings")
                return self.settings_api(method, path)

            return self.send_error_json(404, "Not found")

        def time_api(self, method, path, qs, user):
            owner = user["role"] == "owner"
            me = user.get("worker_id")
            actor = user["name"]

            def mine(entry):
                return owner or (me and entry and entry["worker_id"] == me)

            def period():
                start = qs.get("start", [date.today().replace(day=1).isoformat()])[0]
                end = qs.get("end", [date.today().isoformat()])[0]
                return start, end

            if path == "/api/workers":
                if method == "GET":
                    rows = db.list_workers(include_inactive=owner and qs.get("all", ["0"])[0] == "1")
                    if not owner:
                        rows = [{"id": w["id"], "name": w["name"]} for w in rows]
                    return self.send_json(rows)
                if method == "POST" and owner:
                    w = db.create_worker(self.body())
                    db.log(f"Added team member {w['name']}", "web", actor=actor)
                    return self.send_json(w, 201)
            m = re.fullmatch(r"/api/workers/(\d+)", path)
            if m and method == "PUT" and owner:
                w = db.update_worker(int(m.group(1)), self.body())
                studio.bus.publish("changed", {})
                return self.send_json(w)

            m = re.fullmatch(r"/api/bookings/(\d+)/timelog", path)
            if m and method == "GET":
                rows = db.entries_for_booking(int(m.group(1)))
                return self.send_json([r for r in rows if mine(r)])

            if path == "/api/timelog" and method == "GET":
                start, end = period()
                wid = qs.get("worker_id", [None])[0]
                if not owner:
                    if not me:
                        return self.send_json([])
                    wid = me
                return self.send_json(db.list_entries(start, end, int(wid) if wid else None))
            if path == "/api/timelog/summary" and method == "GET":
                start, end = period()
                if not owner and not me:
                    return self.send_json({"rows": [], "mileage_rate": 0})
                rows = db.totals(start, end, None if owner else me)
                return self.send_json({"rows": rows, "mileage_rate": float(db.get_setting("mileage_rate") or 0)})
            if path == "/api/timelog.csv" and method == "GET":
                start, end = period()
                rows = db.list_entries(start, end, None if owner else (me or -1))
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["Date", "Worker", "Booking", "Client", "Shoot type", "Location", "Hours",
                            "Miles to site", "Miles back", "Total miles", "Note"])
                for r in rows:
                    w.writerow([r["date"], r["worker_name"], r["booking_id"] or "", r["client_name"] or "",
                                r["shoot_type"] or "", r["location"] or "", r["hours"], r["miles_to"],
                                r["miles_from"], r["miles"], r["note"]])
                data = buf.getvalue().encode("utf-8-sig")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="hours-miles-{start}-to-{end}.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/timelog" and method == "POST":
                b = self.body()
                if not owner:
                    if not me:
                        raise ValueError("Open the calendar from your own private chat with the bot to log your time")
                    b["worker_id"] = me
                return self.send_json(studio.create_entry(b, "web", actor), 201)
            m = re.fullmatch(r"/api/timelog/(\d+)", path)
            if m:
                eid = int(m.group(1))
                e = db.get_entry(eid)
                if not e:
                    return self.send_error_json(404, "Not found")
                if not mine(e):
                    return self.send_error_json(403, "You can only change your own entries")
                if method == "PUT":
                    b = self.body()
                    if not owner:
                        b.pop("worker_id", None)
                    return self.send_json(studio.update_entry(eid, b, "web", actor))
                if method == "DELETE":
                    studio.delete_entry(eid, "web", actor)
                    return self.send_json({"ok": True})
            return self.send_error_json(404 if owner else 403, "Not found")

        def settings_api(self, method, path):
            if path == "/api/settings" and method == "GET":
                chats = db.list_chats()
                for c in chats:
                    c["link"] = bot.calendar_url(c["chat_id"])
                    c.pop("link_token", None)
                return self.send_json({
                    "studio_name": db.get_setting("studio_name") or "Studio",
                    "owner_name": db.get_setting("owner_name") or "Studio",
                    "public_url": db.get_setting("public_url"),
                    "digest_time": db.get_setting("digest_time", "08:00"),
                    "summary_time": db.get_setting("summary_time", "18:00"),
                    "mileage_rate": db.get_setting("mileage_rate", ""),
                    "has_token": bool(db.get_setting("telegram_token")),
                    "bot": bot.status(), "chats": chats,
                })
            if path == "/api/settings" and method == "PUT":
                b = self.body()
                if "telegram_token" in b:
                    tok = (b["telegram_token"] or "").strip()
                    if tok and not re.fullmatch(r"\d+:[A-Za-z0-9_\-]{30,}", tok):
                        raise ValueError("That doesn't look like a bot token (it should look like 123456:ABC-...)")
                    db.set_setting("telegram_token", tok)
                    bot.reload()
                if "public_url" in b:
                    url = (b["public_url"] or "").strip().rstrip("/")
                    if url and not re.match(r"^https?://", url):
                        raise ValueError("The public address must start with https://")
                    changed = url != db.get_setting("public_url")
                    db.set_setting("public_url", url)
                    if changed:
                        bot.refresh_links()
                if "digest_time" in b:
                    t = (b["digest_time"] or "").strip()
                    if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                        raise ValueError("Digest time should look like 08:00")
                    db.set_setting("digest_time", t)
                if "summary_time" in b:
                    t = (b["summary_time"] or "").strip()
                    if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                        raise ValueError("Summary time should look like 18:00")
                    db.set_setting("summary_time", t)
                if "mileage_rate" in b:
                    r = str(b["mileage_rate"] or "").strip().lstrip("$")
                    if r:
                        float(r)  # validates
                    db.set_setting("mileage_rate", r)
                for k in ("studio_name", "owner_name"):
                    if k in b:
                        db.set_setting(k, (b[k] or "").strip())
                if b.get("new_password"):
                    if len(b["new_password"]) < 8:
                        raise ValueError("Use at least 8 characters")
                    db.set_setting("owner_pw", hash_pw(b["new_password"]))
                    return self.send_json({"ok": True}, headers={
                        "Set-Cookie": self._set_cookie_header(app.owner_cookie())})
                return self.send_json({"ok": True})
            if path == "/api/telegram/test" and method == "POST":
                if not bot.connected:
                    raise ValueError("The bot isn't connected yet")
                n = len(db.notify_chat_ids())
                if not n:
                    raise ValueError("No approved chats with notifications on yet")
                bot.broadcast("👋 Test message from the studio CRM. Notifications are working.")
                return self.send_json({"ok": True, "sent_to": n})
            m = re.fullmatch(r"/api/telegram/chats/(-?\d+)(/[a-z\-]+)?", path)
            if m:
                cid, action = m.group(1), m.group(2)
                chat = db.get_chat(cid)
                if not chat:
                    return self.send_error_json(404, "Unknown chat")
                if method == "PUT" and not action:
                    b = self.body()
                    db.update_chat(cid, approved=b.get("approved"), notify=b.get("notify"),
                                   manager=b.get("manager"))
                    if "approved" in b and bool(b["approved"]) != bool(chat["approved"]):
                        if b["approved"]:
                            if not cid.startswith("-"):
                                db.ensure_worker_for_tg(cid, chat["name"])
                            db.log(f"Approved Telegram chat {chat['name'] or cid}", "web")
                            bot.welcome(cid)
                        else:
                            db.log(f"Removed Telegram access for {chat['name'] or cid}", "web")
                            bot.revoke(cid, "Your access to the studio calendar was turned off.")
                    studio.bus.publish("chats")
                    return self.send_json({"ok": True})
                if method == "POST" and action == "/reset-link":
                    db.reset_chat_token(cid)
                    db.log(f"Reset calendar link for {chat['name'] or cid}", "web")
                    if chat["approved"]:
                        bot.welcome(cid, "🔁 <b>Your calendar link was reset.</b> The old one no longer works; "
                                         "use the button below from now on.")
                    return self.send_json({"ok": True, "link": bot.calendar_url(cid)})
                if method == "POST" and action == "/send-link":
                    if not bot.connected:
                        raise ValueError("The bot isn't connected yet")
                    if not chat["approved"]:
                        raise ValueError("Approve this chat first")
                    bot.welcome(cid)
                    return self.send_json({"ok": True})
                if method == "DELETE" and not action:
                    if chat["approved"]:
                        bot.revoke(cid)
                    db.delete_chat(cid)
                    studio.bus.publish("chats")
                    return self.send_json({"ok": True})
            return self.send_error_json(404, "Not found")

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = studio.bus.subscribe()
            try:
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=20)
                        self.wfile.write(f"data: {msg}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                studio.bus.unsubscribe(q)
                self.close_connection = True

    return Handler


LINK_DEAD = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Link expired</title>
<body style="font-family:system-ui;display:grid;place-items:center;min-height:90vh;color:#3a332c;background:#f6f2ec">
<div style="max-width:340px;text-align:center"><h2 style="font-weight:500">This link isn't active</h2>
<p>It may have been reset by the studio. Open the studio bot in Telegram and send
<b>/calendar</b> to get your current link.</p></div></body>"""


def main():
    app = App()
    host = os.environ.get("STUDIO_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT") or os.environ.get("STUDIO_PORT") or "8000")  # PORT is set by most hosts
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    app.bot.start()
    print(f"\n  Studio CRM running → http://localhost:{port}")
    if app.db.get_setting("public_url"):
        print(f"  Public address      → {app.db.get_setting('public_url')}")
    print("  Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping…")
        server.shutdown()


if __name__ == "__main__":
    main()
