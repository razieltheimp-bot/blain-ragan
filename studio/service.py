"""Business layer: every change goes through here so it is logged, pushed to
open browsers (server-sent events) and pushed to Telegram in one place."""
from __future__ import annotations

import json
import queue
import threading
from datetime import date, datetime, timedelta
from html import escape

from .db import DB

STATUS_EMOJI = {
    "inquiry": "💬", "booked": "📅", "shot": "📸",
    "editing": "🎞", "delivered": "✅", "cancelled": "✖️",
}
FIELD_LABELS = {
    "client_id": "client", "title": "title", "shoot_type": "type", "date": "date",
    "start_time": "time", "duration_min": "length", "location": "location",
    "status": "status", "price": "price", "deposit": "deposit",
    "deposit_paid": "deposit paid", "requests": "client requests", "notes": "notes",
}


# ---- formatting (shared with the bot) ------------------------------------
def money(v) -> str:
    v = float(v or 0)
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"


def nice_date(d: str) -> str:
    dt = datetime.strptime(d, "%Y-%m-%d")
    return dt.strftime("%a %b ") + str(dt.day)


def nice_time(t: str) -> str:
    if not t:
        return "time TBD"
    dt = datetime.strptime(t, "%H:%M")
    return dt.strftime("%I:%M %p").lstrip("0")


def booking_line(b: dict, with_date: bool = True) -> str:
    """One-line HTML summary for Telegram lists."""
    who = escape(b.get("client_name") or b.get("title") or "Untitled")
    parts = [f"{STATUS_EMOJI.get(b['status'], '•')} <b>#{b['id']}</b>"]
    if with_date:
        parts.append(nice_date(b["date"]) + ",")
    parts.append(nice_time(b["start_time"]))
    parts.append(f"— {who}")
    parts.append(f"<i>({escape(b['shoot_type'] or '')})</i>")
    return " ".join(parts)


def booking_card(b: dict) -> str:
    """Full multi-line HTML card for Telegram."""
    who = escape(b.get("client_name") or "No client")
    lines = [
        f"{STATUS_EMOJI.get(b['status'], '•')} <b>#{b['id']} · {escape(b['shoot_type'] or 'Shoot')}</b> — {who}",
        f"🗓 {nice_date(b['date'])}, {nice_time(b['start_time'])}"
        + (f" ({b['duration_min']} min)" if b.get("duration_min") else ""),
    ]
    if b.get("title"):
        lines.append(f"📝 {escape(b['title'])}")
    if b.get("location"):
        lines.append(f"📍 {escape(b['location'])}")
    lines.append(f"Status: <b>{b['status'].title()}</b>")
    if b.get("price"):
        dep = ""
        if b.get("deposit"):
            dep = f" · deposit {money(b['deposit'])} {'paid ✔' if b['deposit_paid'] else 'unpaid'}"
        lines.append(f"💵 {money(b['price'])}{dep}")
    if b.get("client_phone"):
        lines.append(f"☎️ {escape(b['client_phone'])}")
    if b.get("requests"):
        lines.append(f"✨ <b>Client wants:</b> {escape(b['requests'])}")
    if b.get("notes"):
        lines.append(f"🗒 {escape(b['notes'])}")
    return "\n".join(lines)


def describe_changes(db: DB, changes: dict) -> str:
    out = []
    for k, (old, new) in changes.items():
        label = FIELD_LABELS.get(k, k)
        if k == "client_id":
            new_c = db.get_client(new) if new else None
            out.append(f"client → {new_c['name'] if new_c else 'none'}")
        elif k == "deposit_paid":
            out.append("deposit marked paid" if new else "deposit marked unpaid")
        elif k == "date":
            out.append(f"moved {nice_date(old)} → {nice_date(new)}" if old else f"date → {nice_date(new)}")
        elif k == "start_time":
            out.append(f"time {nice_time(old)} → {nice_time(new)}")
        elif k == "status":
            out.append(f"status {str(old).title()} → {str(new).title()}")
        elif k in ("price", "deposit"):
            out.append(f"{label} {money(old)} → {money(new)}")
        elif k == "notes":
            out.append("notes updated")
        elif k == "requests":
            out.append("client requests updated")
        else:
            out.append(f"{label} → {new}")
    return "; ".join(out)


def num(v) -> str:
    v = round(float(v or 0), 2)
    return f"{v:g}"


def week_bounds(day: date) -> tuple[date, date]:
    """Work weeks run Monday to Sunday."""
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def month_bounds(day: date) -> tuple[date, date]:
    first = day.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1)


def entry_line(e: dict) -> str:
    what = e.get("client_name") or (f"#{e['booking_id']}" if e.get("booking_id") else "general")
    bits = []
    if e.get("hours"):
        bits.append(f"{num(e['hours'])} h")
    if e.get("miles_to") or e.get("miles_from"):
        bits.append(f"{num(e['miles_to'])} + {num(e['miles_from'])} mi")
    if e.get("clock_in"):
        bits.append("⏱ on the clock")
    return f"{nice_date(e['date'])} · {escape(what)} — {', '.join(bits) or 'nothing logged'}"


# ---- live browser updates -------------------------------------------------
class EventBus:
    def __init__(self):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, kind: str, payload: dict | None = None) -> None:
        msg = json.dumps({"type": kind, **(payload or {})}, default=str)
        with self._lock:
            for q in list(self._subs):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass


class Studio:
    """Holds the db, the event bus and a handle to the bot (set later)."""

    def __init__(self, db: DB):
        self.db = db
        self.bus = EventBus()
        self.bot = None  # telegram_bot.TelegramBot, attached by server

    # Push a message to every approved Telegram chat that has notifications on.
    def push(self, text: str, booking_id: int | None = None, skip_chat: str | None = None) -> None:
        if self.bot:
            self.bot.broadcast(text, booking_id=booking_id, skip_chat=skip_chat)

    def _after(self, message: str, source: str, actor: str, booking_id: int | None,
               push_text: str | None, skip_chat: str | None) -> None:
        act = self.db.log(message, source=source, booking_id=booking_id, actor=actor)
        self.bus.publish("changed", {"activity": act})
        if push_text:
            by = f"\n<i>via {escape(source)}{(' · ' + escape(actor)) if actor else ''}</i>"
            self.push(push_text + by, booking_id=booking_id, skip_chat=skip_chat)

    # ---- bookings ----------------------------------------------------------
    def create_booking(self, data: dict, source="web", actor="", skip_chat=None) -> dict:
        b = self.db.create_booking(data)
        who = b.get("client_name") or b.get("title") or "untitled"
        self._after(
            f"New {b['shoot_type']} shoot for {who} on {nice_date(b['date'])}",
            source, actor, b["id"],
            "🆕 <b>New booking</b>\n" + booking_card(b), skip_chat,
        )
        return b

    def update_booking(self, bid: int, data: dict, source="web", actor="", skip_chat=None) -> dict:
        b, changes = self.db.update_booking(bid, data)
        if changes:
            who = b.get("client_name") or b.get("title") or f"#{bid}"
            desc = describe_changes(self.db, changes)
            self._after(
                f"{who}: {desc}", source, actor, bid,
                f"✏️ <b>Updated #{bid}</b> — {escape(desc)}\n\n" + booking_card(b), skip_chat,
            )
        return b

    def delete_booking(self, bid: int, source="web", actor="", skip_chat=None) -> None:
        b = self.db.delete_booking(bid)
        if b:
            who = b.get("client_name") or b.get("title") or f"#{bid}"
            self._after(
                f"Deleted {b['shoot_type']} shoot for {who} ({nice_date(b['date'])})",
                source, actor, None,
                f"🗑 <b>Deleted #{bid}</b> — {escape(who)}, {nice_date(b['date'])}", skip_chat,
            )

    # ---- clients -----------------------------------------------------------
    def create_client(self, data: dict, source="web", actor="") -> dict:
        c = self.db.create_client(data)
        self._after(f"Added client {c['name']}", source, actor, None, None, None)
        return c

    def update_client(self, cid: int, data: dict, source="web", actor="") -> dict:
        c = self.db.update_client(cid, data)
        self._after(f"Updated client {c['name']}", source, actor, None, None, None)
        return c

    def delete_client(self, cid: int, source="web", actor="") -> None:
        c = self.db.get_client(cid)
        self.db.delete_client(cid)
        if c:
            self._after(f"Removed client {c['name']}", source, actor, None, None, None)

    # ---- digest --------------------------------------------------------------
    def agenda_text(self, day: date, title: str) -> str:
        d = day.isoformat()
        rows = self.db.list_bookings(d, d, include_cancelled=False)
        if not rows:
            return f"<b>{title}</b> — {nice_date(d)}\nNo shoots scheduled."
        body = "\n".join(booking_line(b, with_date=False) for b in rows)
        return f"<b>{title}</b> — {nice_date(d)}\n{body}"

    # ---- hours & mileage ---------------------------------------------------
    def _entry_msg(self, e: dict, verb: str) -> str:
        what = e.get("client_name") or (f"booking #{e['booking_id']}" if e.get("booking_id") else nice_date(e["date"]))
        bits = []
        if e.get("hours"):
            bits.append(f"{num(e['hours'])} h")
        if e.get("miles"):
            bits.append(f"{num(e['miles'])} mi")
        return f"{e['worker_name']} {verb} {', '.join(bits) or 'time'} for {what}"

    def create_entry(self, data: dict, source="web", actor="") -> dict:
        e = self.db.create_entry(data)
        self._after(self._entry_msg(e, "logged"), source, actor, e.get("booking_id"), None, None)
        return e

    def update_entry(self, eid: int, data: dict, source="web", actor="") -> dict:
        e = self.db.update_entry(eid, data)
        if not e.get("clock_in"):
            self._after(self._entry_msg(e, "updated to"), source, actor, e.get("booking_id"), None, None)
        else:
            self.bus.publish("changed", {})
        return e

    def delete_entry(self, eid: int, source="web", actor="") -> None:
        e = self.db.get_entry(eid)
        self.db.delete_entry(eid)
        if e:
            self._after(f"Removed a time entry for {e['worker_name']} ({nice_date(e['date'])})",
                        source, actor, None, None, None)

    def upsert_entry(self, worker_id: int, booking_id: int | None, day: str, data: dict,
                     source="telegram", actor="") -> dict:
        e = self.db.find_entry(worker_id, booking_id, day)
        if e:
            return self.update_entry(e["id"], data, source, actor)
        return self.create_entry({"worker_id": worker_id, "booking_id": booking_id, "date": day, **data},
                                 source, actor)

    def timesheet_text(self, worker: dict, start: date, end: date, title: str, detail: bool = True) -> str:
        rows = self.db.list_entries(start.isoformat(), end.isoformat(), worker["id"])
        hours = sum(r["hours"] or 0 for r in rows)
        miles = sum(r["miles"] or 0 for r in rows)
        rate = float(self.db.get_setting("mileage_rate") or 0)
        lines = [f"<b>{escape(title)}</b> · {escape(worker['name'])}",
                 f"{nice_date(start.isoformat())} – {nice_date(end.isoformat())}",
                 f"⏱ <b>{num(hours)} hours</b>   🚗 <b>{num(miles)} miles</b>"]
        if rate and miles:
            lines.append(f"Mileage at {money(rate) if rate >= 1 else f'${rate:.3f}'.rstrip('0')}/mi: {money(miles * rate)}")
        if detail and rows:
            lines.append("")
            lines += [entry_line(r) for r in rows[-25:]]
        elif not rows:
            lines.append("Nothing logged.")
        return "\n".join(lines)

    def team_text(self, start: date, end: date, title: str) -> str:
        rows = [r for r in self.db.totals(start.isoformat(), end.isoformat()) if r["entries"]]
        lines = [f"<b>{escape(title)}</b> · team", f"{nice_date(start.isoformat())} – {nice_date(end.isoformat())}"]
        if not rows:
            return "\n".join(lines + ["Nothing logged."])
        for r in rows:
            lines.append(f"• {escape(r['worker_name'])}: {num(r['hours'])} h, {num(r['miles'])} mi")
        lines.append(f"<b>Total: {num(sum(r['hours'] for r in rows))} h, {num(sum(r['miles'] for r in rows))} mi</b>")
        return "\n".join(lines)
