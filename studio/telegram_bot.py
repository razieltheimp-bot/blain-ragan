"""Telegram bot: long-polls the Bot API (no webhook or public URL needed),
answers commands, edits bookings, and pushes CRM changes to approved chats.
Standard library only."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from html import escape

from .db import SHOOT_TYPES, STATUSES
from .service import (Studio, booking_card, booking_line, entry_line, money, month_bounds,
                      nice_date, num, week_bounds)

API = "https://api.telegram.org/bot{token}/{method}"

HELP = """<b>Studio bot commands</b>

<b>Open the calendar</b>
/calendar — your permanent link to the studio calendar (also the <b>Calendar</b> button by the text box)

<b>Look things up</b>
/today — today's shoots
/tomorrow — tomorrow's shoots
/week — next 7 days
/month — this month (or <code>/month 2027-01</code>)
/upcoming — next 10 shoots
/show 12 — full details for booking #12
/find jane — search by client, title, place or notes

<b>Make changes</b>
/new 2026-12-14 2pm Jane Doe | Newborn | Studio A | 450
  <i>(date, time, client | type | location | price — only date and client are required)</i>
/status 12 shot — set status (inquiry, booked, shot, editing, delivered, cancelled)
/move 12 2026-12-20 3:30pm — reschedule
/note 12 bring the cream backdrop — add a studio note
/wants 12 golden hour, family + dog — record what the client wants
/paid 12 — mark the deposit paid
/cancel 12 — cancel the booking

<b>Hours &amp; miles</b> <i>(your own log)</i>
/in 12 — clock in for booking #12 (or just /in)
/out — clock out; your hours are added up for you
/hours 12 4.5 — set 4.5 hours on booking #12 (or <code>/hours 4.5</code> for today)
/miles 12 18 22 — booking #12: 18 mi there, 22 back (or <code>/miles 18 22</code> for today)
/mytime — your hours and miles this week and month
/team — everyone's totals (managers only)

Dates: <code>2026-12-14</code>, <code>12/14</code>, <code>today</code>, <code>tomorrow</code>, <code>fri</code>
Tap the buttons under any booking to change its status."""

COMMANDS = [
    ("calendar", "Open the studio calendar"), ("today", "Today's shoots"), ("tomorrow", "Tomorrow's shoots"),
    ("week", "Next 7 days"), ("month", "This month"), ("upcoming", "Next 10 shoots"),
    ("new", "Add a booking"), ("show", "Booking details"), ("find", "Search"),
    ("status", "Change status"), ("move", "Reschedule"), ("note", "Add a note"), ("wants", "Record what the client wants"),
    ("paid", "Mark deposit paid"), ("in", "Clock in"), ("out", "Clock out"),
    ("hours", "Log hours"), ("miles", "Log miles to and from a site"), ("mytime", "My hours & miles"),
    ("team", "Team hours & miles"), ("cancel", "Cancel a booking"), ("help", "How to use the bot"),
]

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class UserError(Exception):
    """A message to show the Telegram user as-is."""


# ---- parsing helpers --------------------------------------------------------
def parse_date(s: str, today: date | None = None) -> date:
    today = today or date.today()
    s = s.strip().lower()
    if s in ("today", "tod"):
        return today
    if s in ("tomorrow", "tmr", "tom"):
        return today + timedelta(days=1)
    if s[:3] in WEEKDAYS and s.isalpha():
        delta = (WEEKDAYS.index(s[:3]) - today.weekday()) % 7
        return today + timedelta(days=delta or 7)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", s)
    if m:
        d = date(today.year, int(m.group(1)), int(m.group(2)))
        if d < today - timedelta(days=30):  # "1/5" in December means next January
            d = d.replace(year=today.year + 1)
        return d
    raise UserError(f"I couldn't read the date “{escape(s)}”. Try 2026-12-14, 12/14, tomorrow or fri.")


TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm|a|p)?$", re.I)


def parse_time(s: str) -> str | None:
    """Returns HH:MM or None if `s` doesn't look like a time."""
    m = TIME_RE.match(s.strip())
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if not ap and m.group(2) is None:
        return None  # a bare number like "450" is not a time
    if ap.startswith("p") and h < 12:
        h += 12
    if ap.startswith("a") and h == 12:
        h = 0
    if not (0 <= h < 24 and 0 <= mi < 60):
        return None
    return f"{h:02d}:{mi:02d}"


def parse_amount(s: str) -> float:
    try:
        return float(s.replace("$", "").replace(",", "").strip())
    except ValueError:
        raise UserError(f"“{escape(s)}” isn't a price. Use a number like 450.")


def match_type(s: str) -> str:
    s = s.strip()
    for t in SHOOT_TYPES:
        if t.lower() == s.lower() or t.lower().startswith(s.lower()):
            return t
    return s.title() or "Portrait"


def match_status(s: str) -> str:
    s = s.strip().lower()
    for st in STATUSES:
        if st.startswith(s):
            return st
    raise UserError(f"Unknown status “{escape(s)}”. Use: {', '.join(STATUSES)}")


def keyboard(bid: int) -> dict:
    return {"inline_keyboard": [
        [{"text": "📅 Booked", "callback_data": f"st:{bid}:booked"},
         {"text": "📸 Shot", "callback_data": f"st:{bid}:shot"},
         {"text": "🎞 Editing", "callback_data": f"st:{bid}:editing"},
         {"text": "✅ Delivered", "callback_data": f"st:{bid}:delivered"}],
        [{"text": "💵 Deposit paid", "callback_data": f"dp:{bid}"},
         {"text": "✖️ Cancel", "callback_data": f"st:{bid}:cancelled"}],
    ]}


class TelegramBot:
    def __init__(self, studio: Studio):
        self.studio = studio
        self.db = studio.db
        self.token = ""
        self.offset = 0
        self.username = ""
        self.error = ""
        self.connected = False
        self._stop = threading.Event()
        self._wake = threading.Event()

    # ---- Bot API -------------------------------------------------------------
    def call(self, method: str, http_timeout: float = 15, token: str | None = None, **params):
        token = token or self.token
        if not token:
            raise RuntimeError("No bot token set")
        data = json.dumps(params).encode()
        req = urllib.request.Request(
            API.format(token=token, method=method), data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                body = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
            except Exception:
                raise RuntimeError(f"Telegram HTTP {e.code}") from None
        if not body.get("ok"):
            raise RuntimeError(body.get("description") or "Telegram error")
        return body["result"]

    def send(self, chat_id, text: str, booking_id: int | None = None, markup: dict | None = None) -> dict:
        params = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML",
                  "disable_web_page_preview": True}
        if booking_id:
            params["reply_markup"] = keyboard(booking_id)
        if markup:
            params["reply_markup"] = markup
        return self.call("sendMessage", **params)

    # ---- permanent calendar links ------------------------------------------
    def calendar_url(self, chat_id) -> str | None:
        base = self.db.get_setting("public_url").strip().rstrip("/")
        chat = self.db.get_chat(chat_id)
        if not base or not chat or not chat["approved"] or not chat["link_token"]:
            return None
        return f"{base}/c/{chat['link_token']}"

    @staticmethod
    def _is_private(chat_id) -> bool:
        return not str(chat_id).startswith("-")  # group and channel ids are negative

    def set_menu_button(self, chat_id) -> None:
        """Pins a 'Calendar' button next to the chat's text box (private chats, https only)."""
        url = self.calendar_url(chat_id)
        if url and url.startswith("https://") and self._is_private(chat_id):
            button = {"type": "web_app", "text": "Calendar", "web_app": {"url": url}}
        else:
            button = {"type": "commands"}
        try:
            self.call("setChatMenuButton", chat_id=int(chat_id), menu_button=button)
        except Exception:
            pass

    def send_calendar_link(self, chat_id, intro: str = "") -> bool:
        url = self.calendar_url(chat_id)
        if not url:
            self.send(chat_id, (intro + "\n\n" if intro else "")
                      + "📅 The calendar link isn't ready yet: the studio owner needs to add the app's "
                        "public address under <b>Settings → Telegram</b>.")
            return False
        text = ((intro + "\n\n") if intro else "") + (
            "📅 <b>Your studio calendar</b>\n"
            "This link is yours and doesn't change. Open it any time to see the month, add shoots "
            "and update what each client wants.\n\n"
            f"{escape(url)}\n\n<i>Don't forward it: anyone with this link can edit the calendar.</i>")
        use_webapp = url.startswith("https://") and self._is_private(chat_id)
        btn = {"text": "📅 Open calendar"}
        btn.update({"web_app": {"url": url}} if use_webapp else {"url": url})
        try:
            msg = self.send(chat_id, text, markup={"inline_keyboard": [[btn]]})
        except RuntimeError:
            msg = self.send(chat_id, text)  # e.g. Telegram rejects http:// or localhost buttons
        try:
            self.call("pinChatMessage", chat_id=chat_id, message_id=msg["message_id"],
                      disable_notification=True)
        except Exception:
            pass  # bot may lack pin rights in a group
        self.set_menu_button(chat_id)
        return True

    def welcome(self, chat_id, intro: str = "") -> None:
        """Sends the chat its calendar link (on approval, reset, or 'Send link' in Settings)."""
        if not self.connected:
            return
        intro = intro or ("✅ <b>You're approved!</b> You'll get booking updates here. "
                          "Send /help to see what I can do.")
        def go():
            try:
                self.send_calendar_link(chat_id, intro)
            except Exception as e:
                self.error = f"Couldn't message chat {chat_id}: {e}"
        threading.Thread(target=go, daemon=True).start()

    def revoke(self, chat_id, message: str = "") -> None:
        """Remove the Calendar button (after unapproving or resetting a link)."""
        if not self.connected:
            return
        def go():
            self.set_menu_button(chat_id)
            if message:
                try:
                    self.send(chat_id, message)
                except Exception:
                    pass
        threading.Thread(target=go, daemon=True).start()

    def refresh_links(self) -> None:
        """Public address changed: update every approved chat's Calendar button."""
        if not self.connected:
            return
        def go():
            for cid in [r["chat_id"] for r in self.db.list_chats() if r["approved"]]:
                self.set_menu_button(cid)
        threading.Thread(target=go, daemon=True).start()

    def broadcast(self, text: str, booking_id: int | None = None, skip_chat: str | None = None) -> None:
        if not self.token:
            return
        chats = [c for c in self.db.notify_chat_ids() if c != str(skip_chat)]

        def go():
            for cid in chats:
                try:
                    exists = booking_id and self.db.get_booking(booking_id)
                    self.send(cid, text, booking_id if exists else None)
                except Exception as e:  # one bad chat shouldn't stop the rest
                    self.error = f"Couldn't message chat {cid}: {e}"
        threading.Thread(target=go, daemon=True).start()

    def status(self) -> dict:
        return {"configured": bool(self.token), "connected": self.connected,
                "username": self.username, "error": self.error}

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._poll_loop, name="telegram-poll", daemon=True).start()
        threading.Thread(target=self._digest_loop, name="telegram-digest", daemon=True).start()

    def reload(self) -> None:
        """Called when the token changes in Settings."""
        self._wake.set()

    def _connect(self, token: str) -> None:
        self.token, self.offset, self.connected, self.username = token, 0, False, ""
        if not token:
            self.error = ""
            return
        try:
            me = self.call("getMe")
            self.username = me.get("username", "")
            self.call("deleteWebhook")  # polling and webhooks can't both be active
            self.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
            self.connected, self.error = True, ""
        except Exception as e:
            self.error = f"Couldn't connect: {e}"
        self.studio.bus.publish("bot", self.status())

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            token = self.db.get_setting("telegram_token")
            if token != self.token or (token and not self.connected and self._wake.is_set()):
                self._wake.clear()
                self._connect(token)
            if not self.connected:
                self._wake.wait(10)
                continue
            try:
                updates = self.call("getUpdates", http_timeout=35, offset=self.offset, timeout=25,
                                    allowed_updates=["message", "callback_query"])
                was_err, self.error = bool(self.error), ""
                if was_err:
                    self.studio.bus.publish("bot", self.status())
            except Exception as e:
                self.error = f"Polling failed: {e}"
                self.studio.bus.publish("bot", self.status())
                if "Unauthorized" in str(e) or "Not Found" in str(e):
                    self.connected = False
                self._wake.wait(5)
                continue
            for u in updates:
                self.offset = u["update_id"] + 1
                try:
                    self._handle(u)
                except Exception as e:
                    self.error = f"Error handling update: {e}"

    def _summaries(self, now: datetime) -> None:
        at = self.db.get_setting("summary_time", "18:00")
        if not at or now.strftime("%H:%M") < at:
            return
        today = now.date()
        jobs = []
        if today.weekday() == 6 and self.db.get_setting("summary_week_last") != today.isoformat():
            self.db.set_setting("summary_week_last", today.isoformat())
            jobs.append(("🗓 Week totals", *week_bounds(today)))
        if (today + timedelta(days=1)).day == 1 and self.db.get_setting("summary_month_last") != today.isoformat():
            self.db.set_setting("summary_month_last", today.isoformat())
            jobs.append((f"📆 {today.strftime('%B')} totals", *month_bounds(today)))
        for title, start, end in jobs:
            for t in self.db.totals(start.isoformat(), end.isoformat()):
                if t["tg_user_id"] and t["entries"]:
                    w = self.db.get_worker(t["worker_id"])
                    try:
                        self.send(t["tg_user_id"], self.studio.timesheet_text(w, start, end, title))
                    except Exception:
                        pass  # they may never have opened a private chat with the bot
            for cid in self.db.manager_chat_ids():
                try:
                    self.send(cid, self.studio.team_text(start, end, title))
                except Exception:
                    pass

    def _digest_loop(self) -> None:
        while not self._stop.wait(30):
            if self.connected:
                try:
                    self._summaries(datetime.now())
                except Exception as e:
                    self.error = f"Summary failed: {e}"
            at = self.db.get_setting("digest_time", "08:00")
            if not at or not self.connected:
                continue
            now = datetime.now()
            today = now.date().isoformat()
            if now.strftime("%H:%M") >= at and self.db.get_setting("digest_last") != today:
                self.db.set_setting("digest_last", today)
                text = (self.studio.agenda_text(now.date(), "☀️ Today")
                        + "\n\n" + self.studio.agenda_text(now.date() + timedelta(days=1), "Tomorrow"))
                self.broadcast(text)

    # ---- incoming ----------------------------------------------------------
    @staticmethod
    def _who(user: dict) -> str:
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
        return name or user.get("username") or str(user.get("id", ""))

    def _gate(self, chat: dict) -> bool:
        cid = str(chat["id"])
        title = chat.get("title") or self._who(chat)
        existed = self.db.one("SELECT 1 FROM telegram_chats WHERE chat_id = ?", (cid,))
        self.db.seen_chat(cid, title)
        if not existed:
            self.studio.bus.publish("chats")
        return self.db.is_approved(cid)

    def _handle(self, u: dict) -> None:
        if "callback_query" in u:
            return self._handle_callback(u["callback_query"])
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat = msg.get("chat")
        if not chat or not text:
            return
        cid = str(chat["id"])
        if not self._gate(chat):
            if text.startswith("/"):
                self.send(cid, "👋 Hi! This chat isn't approved yet.\n\n"
                               f"Your chat ID is <code>{cid}</code>. Ask the studio owner to approve it "
                               "under <b>Settings → Telegram</b> in the CRM, then send /help.")
            return
        if not text.startswith("/"):
            return
        cmd, _, args = text.partition(" ")
        cmd = cmd[1:].split("@")[0].lower()
        self._from = msg.get("from") or {}
        actor = self._who(self._from)
        handler = getattr(self, f"cmd_{cmd}", None)
        try:
            if not handler:
                raise UserError("I don't know that one. Send /help for the list.")
            handler(cid, args.strip(), actor)
        except UserError as e:
            self.send(cid, f"⚠️ {e}")
        except ValueError as e:
            self.send(cid, f"⚠️ {escape(str(e))}")

    def _handle_callback(self, cq: dict) -> None:
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        cid = str(chat.get("id", ""))
        if not cid or not self.db.is_approved(cid):
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="This chat isn't approved.")
            return
        actor = self._who(cq.get("from") or {})
        kind, _, rest = (cq.get("data") or "").partition(":")
        try:
            if kind == "st":
                bid_s, _, st = rest.partition(":")
                bid = int(bid_s)
                self._require(bid)
                b = self.studio.update_booking(bid, {"status": st}, "telegram", actor, skip_chat=cid)
                note = f"Marked {st}"
            elif kind == "dp":
                bid = int(rest)
                self._require(bid)
                b = self.studio.update_booking(bid, {"deposit_paid": 1}, "telegram", actor, skip_chat=cid)
                note = "Deposit marked paid"
            else:
                return
        except UserError as e:
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text=re.sub("<[^>]+>", "", str(e)))
            return
        self.call("answerCallbackQuery", callback_query_id=cq["id"], text=note)
        try:
            self.call("editMessageText", chat_id=cid, message_id=msg["message_id"],
                      text=booking_card(b) + f"\n<i>{escape(note)} by {escape(actor)}</i>",
                      parse_mode="HTML", reply_markup=keyboard(bid))
        except RuntimeError:
            pass  # "message is not modified" etc.

    # ---- commands ----------------------------------------------------------
    def _require(self, bid: int) -> dict:
        b = self.db.get_booking(bid)
        if not b:
            raise UserError(f"There's no booking #{bid}.")
        return b

    @staticmethod
    def _id(args: str) -> tuple[int, str]:
        first, _, rest = args.strip().lstrip("#").partition(" ")
        if not first.isdigit():
            raise UserError("Start with the booking number, like <code>/show 12</code>. "
                            "Numbers appear as #12 in lists.")
        return int(first), rest.strip()

    def _list(self, cid: str, title: str, start: date, end: date, empty: str) -> None:
        rows = self.db.list_bookings(start.isoformat(), end.isoformat(), include_cancelled=False)
        if not rows:
            return self.send(cid, f"<b>{title}</b>\n{empty}")
        total = sum(b["price"] or 0 for b in rows)
        body = "\n".join(booking_line(b, with_date=start != end) for b in rows)
        foot = f"\n\n{len(rows)} shoot{'s' if len(rows) != 1 else ''}" + (f" · {money(total)}" if total else "")
        self.send(cid, f"<b>{title}</b>\n{body}{foot}")

    def cmd_start(self, cid, args, actor):
        self.send(cid, f"Welcome, {escape(actor)}! You're connected to the studio calendar.\n\n" + HELP)

    def cmd_help(self, cid, args, actor):
        self.send(cid, HELP)

    def cmd_calendar(self, cid, args, actor):
        self.send_calendar_link(cid)

    cmd_link = cmd_app = cmd_cal = cmd_calendar

    def cmd_today(self, cid, args, actor):
        d = date.today()
        self._list(cid, f"Today · {nice_date(d.isoformat())}", d, d, "No shoots today.")

    def cmd_tomorrow(self, cid, args, actor):
        d = date.today() + timedelta(days=1)
        self._list(cid, f"Tomorrow · {nice_date(d.isoformat())}", d, d, "No shoots tomorrow.")

    def cmd_week(self, cid, args, actor):
        d = date.today()
        self._list(cid, "Next 7 days", d, d + timedelta(days=6), "Nothing booked this week.")

    def cmd_month(self, cid, args, actor):
        try:
            first = datetime.strptime(args, "%Y-%m").date() if args else date.today().replace(day=1)
        except ValueError:
            raise UserError("Use <code>/month</code> or <code>/month 2027-01</code>.")
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        self._list(cid, first.strftime("%B %Y"), first, nxt - timedelta(days=1), "Nothing booked this month.")

    def cmd_upcoming(self, cid, args, actor):
        rows = self.db.q(
            self.db._BOOKING_SELECT + "WHERE b.date >= ? AND b.status != 'cancelled' "
            "ORDER BY b.date, b.start_time LIMIT 10", (date.today().isoformat(),))
        if not rows:
            return self.send(cid, "Nothing upcoming.")
        self.send(cid, "<b>Upcoming</b>\n" + "\n".join(booking_line(b) for b in rows))

    def cmd_show(self, cid, args, actor):
        bid, _ = self._id(args)
        self.send(cid, booking_card(self._require(bid)), booking_id=bid)

    def cmd_find(self, cid, args, actor):
        if not args:
            raise UserError("What should I look for? e.g. <code>/find jane</code>")
        rows = self.db.search_bookings(args)
        if not rows:
            return self.send(cid, f"No bookings match “{escape(args)}”.")
        self.send(cid, f"<b>Matches for “{escape(args)}”</b>\n" + "\n".join(booking_line(b) for b in rows))

    def cmd_new(self, cid, args, actor):
        if not args:
            raise UserError("Format:\n<code>/new 2026-12-14 2pm Jane Doe | Newborn | Studio A | 450</code>\n"
                            "Only the date and client name are required.")
        head, *rest = [p.strip() for p in args.split("|")]
        words = head.split()
        if not words:
            raise UserError("Start with a date, e.g. <code>/new tomorrow 2pm Jane Doe</code>")
        d = parse_date(words.pop(0))
        t = ""
        if words:
            # allow "2 pm" as two words
            two = " ".join(words[:2])
            if len(words) > 1 and parse_time(two):
                t, words = parse_time(two), words[2:]
            elif parse_time(words[0]):
                t, words = parse_time(words[0]), words[1:]
        name = " ".join(words).strip()
        if not name:
            raise UserError("Who is the client? e.g. <code>/new 12/14 2pm Jane Doe</code>")
        data = {"date": d.isoformat(), "start_time": t, "client_name": name, "status": "booked"}
        if len(rest) > 0 and rest[0]:
            data["shoot_type"] = match_type(rest[0])
        if len(rest) > 1 and rest[1]:
            data["location"] = rest[1]
        if len(rest) > 2 and rest[2]:
            data["price"] = parse_amount(rest[2])
        b = self.studio.create_booking(data, "telegram", actor, skip_chat=cid)
        self.send(cid, "🆕 <b>Booked!</b>\n" + booking_card(b), booking_id=b["id"])

    def cmd_status(self, cid, args, actor):
        bid, rest = self._id(args)
        if not rest:
            raise UserError(f"Which status? e.g. <code>/status {bid} shot</code>\nOptions: {', '.join(STATUSES)}")
        self._require(bid)
        b = self.studio.update_booking(bid, {"status": match_status(rest)}, "telegram", actor, skip_chat=cid)
        self.send(cid, "✏️ Updated\n" + booking_card(b), booking_id=bid)

    def cmd_move(self, cid, args, actor):
        bid, rest = self._id(args)
        parts = rest.split()
        if not parts:
            raise UserError(f"Move to when? e.g. <code>/move {bid} 12/20 3pm</code>")
        self._require(bid)
        data = {"date": parse_date(parts[0]).isoformat()}
        if len(parts) > 1:
            t = parse_time(" ".join(parts[1:]))
            if not t:
                raise UserError(f"I couldn't read the time “{escape(' '.join(parts[1:]))}”. Try 3pm or 15:30.")
            data["start_time"] = t
        b = self.studio.update_booking(bid, data, "telegram", actor, skip_chat=cid)
        self.send(cid, "📆 Rescheduled\n" + booking_card(b), booking_id=bid)

    def cmd_note(self, cid, args, actor):
        bid, rest = self._id(args)
        if not rest:
            raise UserError(f"What's the note? e.g. <code>/note {bid} bring the cream backdrop</code>")
        b = self._require(bid)
        stamp = datetime.now().strftime("%b %d")
        notes = (b["notes"] + "\n" if b["notes"] else "") + f"[{stamp} {actor}] {rest}"
        b = self.studio.update_booking(bid, {"notes": notes}, "telegram", actor, skip_chat=cid)
        self.send(cid, "🗒 Note added\n" + booking_card(b), booking_id=bid)

    # ---- hours & miles -----------------------------------------------------
    def _me(self) -> dict:
        user = getattr(self, "_from", {}) or {}
        if not user.get("id"):
            raise UserError("I couldn't tell who sent that.")
        return self.db.ensure_worker_for_tg(str(user["id"]), self._who(user))

    def _numbers(self, args: str) -> tuple[int | None, list[float], str]:
        """Splits '#12 18 22 note text' into (booking_id, [numbers], note). A leading '#' marks a booking."""
        words, booking, nums = args.split(), None, []
        if words and words[0].startswith("#"):
            if not words[0][1:].isdigit():
                raise UserError("Booking numbers look like #12.")
            booking = int(words.pop(0)[1:])
        while words:
            try:
                nums.append(float(words[0].replace(",", "")))
                words.pop(0)
            except ValueError:
                break
        return booking, nums, " ".join(words)

    def _entry_reply(self, e: dict, head: str) -> str:
        w = self.db.get_worker(e["worker_id"])
        wk = week_bounds(date.today())
        rows = self.db.list_entries(wk[0].isoformat(), wk[1].isoformat(), w["id"])
        return (f"{head}\n{entry_line(e)}\n\nThis week so far: <b>{num(sum(r['hours'] for r in rows))} h</b>, "
                f"<b>{num(sum(r['miles'] for r in rows))} mi</b>")

    def cmd_in(self, cid, args, actor):
        me = self._me()
        booking, nums, _ = self._numbers(args)
        if booking is None and nums and nums[0] == int(nums[0]):
            booking = int(nums[0])
        if booking:
            self._require(booking)
        open_e = self.db.open_clock(me["id"])
        if open_e:
            since = datetime.fromisoformat(open_e["clock_in"]).strftime("%I:%M %p").lstrip("0")
            raise UserError(f"You're already clocked in since {since}. Send /out first.")
        day = self.db.get_booking(booking)["date"] if booking else date.today().isoformat()
        e = self.studio.upsert_entry(me["id"], booking, day,
                                     {"clock_in": datetime.now().isoformat(timespec="seconds")}, "telegram", actor)
        what = f" for #{booking} ({escape(e.get('client_name') or '')})" if booking else ""
        self.send(cid, f"⏱ Clocked in{what} at {datetime.now().strftime('%I:%M %p').lstrip('0')}. Send /out when you're done.")

    def cmd_out(self, cid, args, actor):
        me = self._me()
        e = self.db.open_clock(me["id"])
        if not e:
            raise UserError("You're not clocked in. Use /in, or log time directly with <code>/hours 4.5</code>.")
        started = datetime.fromisoformat(e["clock_in"])
        worked = max(0.0, (datetime.now() - started).total_seconds() / 3600)
        if worked > 16:
            raise UserError(f"That would be {num(round(worked, 1))} hours: looks like a missed clock-out. "
                            f"Set the real time with <code>/hours {('#' + str(e['booking_id']) + ' ') if e['booking_id'] else ''}5</code>.")
        e = self.studio.update_entry(e["id"], {"hours": round((e["hours"] or 0) + worked, 2), "clock_in": ""},
                                     "telegram", actor)
        self.send(cid, self._entry_reply(e, f"✅ Clocked out: {num(round(worked, 2))} h added."))

    def cmd_hours(self, cid, args, actor):
        me = self._me()
        booking, nums, note = self._numbers(args)
        if booking is None and len(nums) >= 2 and nums[0] == int(nums[0]):
            booking, nums = int(nums[0]), nums[1:]
        if not nums:
            raise UserError("How many hours? e.g. <code>/hours 12 4.5</code> for booking #12, or <code>/hours 4.5</code>")
        if booking:
            self._require(booking)
        day = self.db.get_booking(booking)["date"] if booking else date.today().isoformat()
        data = {"hours": nums[0]}
        if note:
            data["note"] = note
        e = self.studio.upsert_entry(me["id"], booking, day, data, "telegram", actor)
        self.send(cid, self._entry_reply(e, "⏱ Hours saved."))

    def cmd_miles(self, cid, args, actor):
        me = self._me()
        booking, nums, note = self._numbers(args)
        if booking is None and len(nums) == 3:
            booking, nums = int(nums[0]), nums[1:]
        if not nums:
            raise UserError("Format: <code>/miles 12 18 22</code> (booking #12, 18 mi there, 22 back)\n"
                            "or <code>/miles 18 22</code> for today without a booking.\n"
                            "One number means the same distance each way.")
        if booking:
            self._require(booking)
        to, back = nums[0], (nums[1] if len(nums) > 1 else nums[0])
        day = self.db.get_booking(booking)["date"] if booking else date.today().isoformat()
        data = {"miles_to": to, "miles_from": back}
        if note:
            data["note"] = note
        e = self.studio.upsert_entry(me["id"], booking, day, data, "telegram", actor)
        self.send(cid, self._entry_reply(e, f"🚗 Miles saved: {num(to)} there, {num(back)} back."))

    def cmd_mytime(self, cid, args, actor):
        me = self._me()
        today = date.today()
        self.send(cid, self.studio.timesheet_text(me, *week_bounds(today), "This week") + "\n\n"
                  + self.studio.timesheet_text(me, *month_bounds(today), today.strftime("%B"), detail=False))

    cmd_time = cmd_mytime

    def cmd_team(self, cid, args, actor):
        if str(cid) not in self.db.manager_chat_ids():
            raise UserError("Team totals are for managers. The owner can turn this on for your chat in Settings.")
        today = date.today()
        self.send(cid, self.studio.team_text(*week_bounds(today), "This week") + "\n\n"
                  + self.studio.team_text(*month_bounds(today), today.strftime("%B")))

    def cmd_wants(self, cid, args, actor):
        bid, rest = self._id(args)
        if not rest:
            raise UserError(f"What does the client want? e.g. <code>/wants {bid} golden hour, family + dog</code>")
        b = self._require(bid)
        reqs = (b["requests"] + "\n" if b["requests"] else "") + rest
        b = self.studio.update_booking(bid, {"requests": reqs}, "telegram", actor, skip_chat=cid)
        self.send(cid, "✨ Client requests updated\n" + booking_card(b), booking_id=bid)

    cmd_requests = cmd_wants

    def cmd_paid(self, cid, args, actor):
        bid, _ = self._id(args)
        self._require(bid)
        b = self.studio.update_booking(bid, {"deposit_paid": 1}, "telegram", actor, skip_chat=cid)
        self.send(cid, "💵 Deposit marked paid\n" + booking_card(b), booking_id=bid)

    def cmd_cancel(self, cid, args, actor):
        bid, _ = self._id(args)
        self._require(bid)
        b = self.studio.update_booking(bid, {"status": "cancelled"}, "telegram", actor, skip_chat=cid)
        self.send(cid, "✖️ Cancelled\n" + booking_card(b), booking_id=bid)
