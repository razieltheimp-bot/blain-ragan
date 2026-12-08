"""SQLite storage for the studio CRM. Standard library only."""
from __future__ import annotations

import secrets
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

STATUSES = ["inquiry", "booked", "shot", "editing", "delivered", "cancelled"]
SHOOT_TYPES = [
    "Portrait", "Wedding", "Engagement", "Family", "Newborn", "Maternity",
    "Headshots", "Event", "Product", "Boudoir", "Other",
]

BOOKING_FIELDS = [
    "client_id", "title", "shoot_type", "date", "start_time", "duration_min",
    "location", "status", "price", "deposit", "deposit_paid", "requests", "notes",
]
CLIENT_FIELDS = ["name", "phone", "email", "telegram", "notes"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    email TEXT DEFAULT '',
    telegram TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    title TEXT DEFAULT '',
    shoot_type TEXT DEFAULT 'Portrait',
    date TEXT NOT NULL,              -- YYYY-MM-DD
    start_time TEXT DEFAULT '',      -- HH:MM, '' = all day / TBD
    duration_min INTEGER DEFAULT 60,
    location TEXT DEFAULT '',
    status TEXT DEFAULT 'inquiry',
    price REAL DEFAULT 0,
    deposit REAL DEFAULT 0,
    deposit_paid INTEGER DEFAULT 0,
    requests TEXT DEFAULT '',        -- what the client wants: shot list, looks, props
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(date);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER,
    source TEXT NOT NULL,            -- web | telegram | system
    actor TEXT DEFAULT '',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_chats (
    chat_id TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    approved INTEGER DEFAULT 0,
    notify INTEGER DEFAULT 1,
    link_token TEXT,                 -- secret in this chat's calendar link
    manager INTEGER DEFAULT 0,       -- gets team hours/mileage summaries
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    tg_user_id TEXT UNIQUE,          -- Telegram user id (same as their private chat id)
    pay_rate REAL DEFAULT 0,         -- per hour, optional
    active INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id INTEGER NOT NULL REFERENCES workers(id) ON DELETE CASCADE,
    booking_id INTEGER REFERENCES bookings(id) ON DELETE SET NULL,
    date TEXT NOT NULL,              -- YYYY-MM-DD
    hours REAL DEFAULT 0,
    miles_to REAL DEFAULT 0,
    miles_from REAL DEFAULT 0,
    clock_in TEXT DEFAULT '',        -- ISO timestamp while clocked in
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_log_date ON work_log(date);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- low level -------------------------------------------------------
    def q(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple | list = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def run(self, sql: str, args: tuple | list = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # ---- settings --------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.run(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---- clients ---------------------------------------------------------
    def list_clients(self) -> list[dict]:
        return self.q(
            "SELECT c.*, COUNT(b.id) AS booking_count, MAX(b.date) AS last_date "
            "FROM clients c LEFT JOIN bookings b ON b.client_id = c.id "
            "GROUP BY c.id ORDER BY c.name COLLATE NOCASE"
        )

    def get_client(self, cid: int) -> dict | None:
        return self.one("SELECT * FROM clients WHERE id = ?", (cid,))

    def find_client_by_name(self, name: str) -> dict | None:
        return self.one(
            "SELECT * FROM clients WHERE name = ? COLLATE NOCASE", (name.strip(),)
        )

    def create_client(self, data: dict) -> dict:
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("Client name is required")
        vals = [str(data.get(f) or "").strip() for f in CLIENT_FIELDS]
        vals[0] = name
        cid = self.run(
            f"INSERT INTO clients({', '.join(CLIENT_FIELDS)}, created_at) "
            f"VALUES({', '.join('?' * len(CLIENT_FIELDS))}, ?)",
            (*vals, now()),
        )
        return self.get_client(cid)

    def update_client(self, cid: int, data: dict) -> dict:
        sets, args = [], []
        for f in CLIENT_FIELDS:
            if f in data:
                sets.append(f"{f} = ?")
                args.append(str(data[f] or "").strip())
        if sets:
            self.run(f"UPDATE clients SET {', '.join(sets)} WHERE id = ?", (*args, cid))
        return self.get_client(cid)

    def delete_client(self, cid: int) -> None:
        self.run("DELETE FROM clients WHERE id = ?", (cid,))

    def get_or_create_client(self, name: str) -> dict:
        return self.find_client_by_name(name) or self.create_client({"name": name})

    # ---- bookings --------------------------------------------------------
    _BOOKING_SELECT = (
        "SELECT b.*, c.name AS client_name, c.phone AS client_phone, "
        "c.email AS client_email, c.telegram AS client_telegram "
        "FROM bookings b LEFT JOIN clients c ON c.id = b.client_id "
    )

    def get_booking(self, bid: int) -> dict | None:
        return self.one(self._BOOKING_SELECT + "WHERE b.id = ?", (bid,))

    def list_bookings(self, start: str, end: str, include_cancelled: bool = True) -> list[dict]:
        sql = self._BOOKING_SELECT + "WHERE b.date >= ? AND b.date <= ? "
        if not include_cancelled:
            sql += "AND b.status != 'cancelled' "
        sql += "ORDER BY b.date, CASE WHEN b.start_time = '' THEN '99' ELSE b.start_time END"
        return self.q(sql, (start, end))

    def search_bookings(self, text: str, limit: int = 10) -> list[dict]:
        like = f"%{text.strip()}%"
        return self.q(
            self._BOOKING_SELECT
            + "WHERE c.name LIKE ? OR b.title LIKE ? OR b.location LIKE ? OR b.notes LIKE ? "
            "OR b.requests LIKE ? ORDER BY b.date DESC LIMIT ?",
            (like, like, like, like, like, limit),
        )

    def bookings_for_client(self, cid: int) -> list[dict]:
        return self.q(self._BOOKING_SELECT + "WHERE b.client_id = ? ORDER BY b.date DESC", (cid,))

    @staticmethod
    def _clean_booking(data: dict) -> dict:
        out = {}
        for f in BOOKING_FIELDS:
            if f not in data:
                continue
            v = data[f]
            if f in ("price", "deposit"):
                v = float(v or 0)
            elif f in ("duration_min",):
                v = int(v or 0)
            elif f == "deposit_paid":
                v = 1 if v in (True, 1, "1", "true", "on") else 0
            elif f == "client_id":
                v = int(v) if v not in (None, "", 0, "0") else None
            elif f == "status":
                v = str(v or "inquiry").lower()
                if v not in STATUSES:
                    raise ValueError(f"Unknown status '{v}'. Use one of: {', '.join(STATUSES)}")
            elif f == "date":
                v = str(v or "")
                datetime.strptime(v, "%Y-%m-%d")  # validates
            elif f == "start_time":
                v = str(v or "").strip()
                if v:
                    v = datetime.strptime(v, "%H:%M").strftime("%H:%M")
            else:
                v = str(v or "").strip()
            out[f] = v
        return out

    def create_booking(self, data: dict) -> dict:
        data = dict(data)
        if not data.get("client_id") and data.get("client_name"):
            data["client_id"] = self.get_or_create_client(data["client_name"])["id"]
        clean = self._clean_booking(data)
        if "date" not in clean:
            raise ValueError("Date is required")
        clean.setdefault("status", "booked")
        ts = now()
        cols = list(clean)
        bid = self.run(
            f"INSERT INTO bookings({', '.join(cols)}, created_at, updated_at) "
            f"VALUES({', '.join('?' * len(cols))}, ?, ?)",
            (*clean.values(), ts, ts),
        )
        return self.get_booking(bid)

    def update_booking(self, bid: int, data: dict) -> tuple[dict, dict]:
        """Returns (new_booking, changes) where changes maps field -> (old, new)."""
        data = dict(data)
        if "client_name" in data and not data.get("client_id"):
            name = (data.get("client_name") or "").strip()
            data["client_id"] = self.get_or_create_client(name)["id"] if name else None
        before = self.get_booking(bid)
        if not before:
            raise KeyError(bid)
        clean = self._clean_booking(data)
        changes = {k: (before.get(k), v) for k, v in clean.items() if before.get(k) != v}
        if changes:
            sets = ", ".join(f"{k} = ?" for k in changes)
            self.run(
                f"UPDATE bookings SET {sets}, updated_at = ? WHERE id = ?",
                (*(v[1] for v in changes.values()), now(), bid),
            )
        return self.get_booking(bid), changes

    def delete_booking(self, bid: int) -> dict | None:
        b = self.get_booking(bid)
        self.run("DELETE FROM bookings WHERE id = ?", (bid,))
        return b

    # ---- activity --------------------------------------------------------
    def log(self, message: str, source: str = "web", booking_id: int | None = None, actor: str = "") -> dict:
        aid = self.run(
            "INSERT INTO activity(booking_id, source, actor, message, created_at) VALUES(?, ?, ?, ?, ?)",
            (booking_id, source, actor, message, now()),
        )
        return self.one("SELECT * FROM activity WHERE id = ?", (aid,))

    def recent_activity(self, limit: int = 30) -> list[dict]:
        return self.q("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,))

    # ---- telegram chats --------------------------------------------------
    def seen_chat(self, chat_id: str, name: str) -> dict:
        self.run(
            "INSERT INTO telegram_chats(chat_id, name, approved, notify, link_token, first_seen) "
            "VALUES(?, ?, 0, 1, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET name = excluded.name",
            (chat_id, name, secrets.token_urlsafe(24), now()),
        )
        return self.get_chat(chat_id)

    def get_chat(self, chat_id: str) -> dict | None:
        return self.one("SELECT * FROM telegram_chats WHERE chat_id = ?", (str(chat_id),))

    def chat_by_token(self, token: str) -> dict | None:
        if not token:
            return None
        return self.one(
            "SELECT * FROM telegram_chats WHERE link_token = ? AND approved = 1", (token,)
        )

    def reset_chat_token(self, chat_id: str) -> str:
        tok = secrets.token_urlsafe(24)
        self.run("UPDATE telegram_chats SET link_token = ? WHERE chat_id = ?", (tok, chat_id))
        return tok

    def list_chats(self) -> list[dict]:
        return self.q("SELECT * FROM telegram_chats ORDER BY approved DESC, first_seen")

    def manager_chat_ids(self) -> list[str]:
        return [r["chat_id"] for r in self.q(
            "SELECT chat_id FROM telegram_chats WHERE approved = 1 AND manager = 1"
        )]

    def update_chat(self, chat_id: str, approved: int | None = None, notify: int | None = None,
                    manager: int | None = None) -> None:
        if manager is not None:
            self.run("UPDATE telegram_chats SET manager = ? WHERE chat_id = ?", (int(manager), chat_id))
        if approved is not None:
            self.run("UPDATE telegram_chats SET approved = ? WHERE chat_id = ?", (int(approved), chat_id))
        if notify is not None:
            self.run("UPDATE telegram_chats SET notify = ? WHERE chat_id = ?", (int(notify), chat_id))

    def delete_chat(self, chat_id: str) -> None:
        self.run("DELETE FROM telegram_chats WHERE chat_id = ?", (chat_id,))

    def approve_chat_ids(self, ids: list[str]) -> None:
        """Pre-approve chats listed in config (TELEGRAM_ALLOWED_CHATS)."""
        for cid in ids:
            self.run(
                "INSERT INTO telegram_chats(chat_id, name, approved, notify, link_token, first_seen) "
                "VALUES(?, '', 1, 1, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET approved = 1",
                (cid, secrets.token_urlsafe(24), now()),
            )

    def is_approved(self, chat_id: str) -> bool:
        row = self.one("SELECT approved FROM telegram_chats WHERE chat_id = ?", (chat_id,))
        return bool(row and row["approved"])

    def notify_chat_ids(self) -> list[str]:
        return [r["chat_id"] for r in self.q(
            "SELECT chat_id FROM telegram_chats WHERE approved = 1 AND notify = 1"
        )]

    # ---- workers ---------------------------------------------------------
    def list_workers(self, include_inactive: bool = False) -> list[dict]:
        sql = "SELECT * FROM workers "
        if not include_inactive:
            sql += "WHERE active = 1 "
        return self.q(sql + "ORDER BY name COLLATE NOCASE")

    def get_worker(self, wid: int) -> dict | None:
        return self.one("SELECT * FROM workers WHERE id = ?", (wid,))

    def worker_for_tg(self, tg_user_id: str) -> dict | None:
        return self.one("SELECT * FROM workers WHERE tg_user_id = ?", (str(tg_user_id),))

    def ensure_worker_for_tg(self, tg_user_id: str, name: str) -> dict:
        w = self.worker_for_tg(tg_user_id)
        if w:
            if not w["active"]:
                self.run("UPDATE workers SET active = 1 WHERE id = ?", (w["id"],))
            return self.get_worker(w["id"])
        wid = self.run(
            "INSERT INTO workers(name, tg_user_id, created_at) VALUES(?, ?, ?)",
            (name or f"Telegram {tg_user_id}", str(tg_user_id), now()),
        )
        return self.get_worker(wid)

    def create_worker(self, data: dict) -> dict:
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("Worker name is required")
        wid = self.run(
            "INSERT INTO workers(name, tg_user_id, pay_rate, created_at) VALUES(?, ?, ?, ?)",
            (name, (str(data.get("tg_user_id") or "").strip() or None), float(data.get("pay_rate") or 0), now()),
        )
        return self.get_worker(wid)

    def update_worker(self, wid: int, data: dict) -> dict:
        if "name" in data:
            if not str(data["name"]).strip():
                raise ValueError("Worker name is required")
            self.run("UPDATE workers SET name = ? WHERE id = ?", (str(data["name"]).strip(), wid))
        if "pay_rate" in data:
            self.run("UPDATE workers SET pay_rate = ? WHERE id = ?", (float(data["pay_rate"] or 0), wid))
        if "active" in data:
            self.run("UPDATE workers SET active = ? WHERE id = ?", (1 if data["active"] else 0, wid))
        if "tg_user_id" in data:
            self.run("UPDATE workers SET tg_user_id = ? WHERE id = ?",
                     ((str(data["tg_user_id"] or "").strip() or None), wid))
        return self.get_worker(wid)

    # ---- hours & mileage -------------------------------------------------
    _LOG_SELECT = (
        "SELECT l.*, w.name AS worker_name, b.shoot_type, b.location, c.name AS client_name, "
        "(l.miles_to + l.miles_from) AS miles "
        "FROM work_log l JOIN workers w ON w.id = l.worker_id "
        "LEFT JOIN bookings b ON b.id = l.booking_id LEFT JOIN clients c ON c.id = b.client_id "
    )
    LOG_FIELDS = ["worker_id", "booking_id", "date", "hours", "miles_to", "miles_from", "note"]

    def get_entry(self, eid: int) -> dict | None:
        return self.one(self._LOG_SELECT + "WHERE l.id = ?", (eid,))

    def list_entries(self, start: str, end: str, worker_id: int | None = None) -> list[dict]:
        sql, args = self._LOG_SELECT + "WHERE l.date >= ? AND l.date <= ? ", [start, end]
        if worker_id:
            sql += "AND l.worker_id = ? "
            args.append(worker_id)
        return self.q(sql + "ORDER BY l.date, w.name COLLATE NOCASE, l.id", args)

    def entries_for_booking(self, bid: int) -> list[dict]:
        return self.q(self._LOG_SELECT + "WHERE l.booking_id = ? ORDER BY w.name COLLATE NOCASE", (bid,))

    def _clean_entry(self, data: dict) -> dict:
        out = {}
        for f in self.LOG_FIELDS:
            if f not in data:
                continue
            v = data[f]
            if f in ("hours", "miles_to", "miles_from"):
                v = round(float(v or 0), 2)
                if v < 0 or v > (24 if f == "hours" else 2000):
                    raise ValueError(f"{f.replace('_', ' ')} looks wrong: {v}")
            elif f in ("worker_id",):
                v = int(v)
            elif f == "booking_id":
                v = int(v) if v not in (None, "", 0, "0") else None
            elif f == "date":
                v = str(v)
                datetime.strptime(v, "%Y-%m-%d")
            else:
                v = str(v or "").strip()
            out[f] = v
        return out

    def create_entry(self, data: dict) -> dict:
        clean = self._clean_entry(data)
        if "worker_id" not in clean or not self.get_worker(clean["worker_id"]):
            raise ValueError("Pick a worker")
        if clean.get("booking_id") and "date" not in clean:
            clean["date"] = self.get_booking(clean["booking_id"])["date"]
        clean.setdefault("date", datetime.now().date().isoformat())
        if data.get("clock_in"):
            clean["clock_in"] = str(data["clock_in"])
        ts = now()
        cols = list(clean)
        eid = self.run(
            f"INSERT INTO work_log({', '.join(cols)}, created_at, updated_at) "
            f"VALUES({', '.join('?' * len(cols))}, ?, ?)", (*clean.values(), ts, ts))
        return self.get_entry(eid)

    def update_entry(self, eid: int, data: dict) -> dict:
        clean = self._clean_entry(data)
        if "clock_in" in data:
            clean["clock_in"] = str(data["clock_in"] or "")
        if clean:
            sets = ", ".join(f"{k} = ?" for k in clean)
            self.run(f"UPDATE work_log SET {sets}, updated_at = ? WHERE id = ?", (*clean.values(), now(), eid))
        return self.get_entry(eid)

    def delete_entry(self, eid: int) -> None:
        self.run("DELETE FROM work_log WHERE id = ?", (eid,))

    def find_entry(self, worker_id: int, booking_id: int | None, day: str) -> dict | None:
        """The one entry a worker keeps per job (or per day when there's no job)."""
        if booking_id:
            return self.one(self._LOG_SELECT + "WHERE l.worker_id = ? AND l.booking_id = ? ORDER BY l.id LIMIT 1",
                            (worker_id, booking_id))
        return self.one(self._LOG_SELECT + "WHERE l.worker_id = ? AND l.booking_id IS NULL AND l.date = ? "
                        "ORDER BY l.id LIMIT 1", (worker_id, day))

    def open_clock(self, worker_id: int) -> dict | None:
        return self.one(self._LOG_SELECT + "WHERE l.worker_id = ? AND l.clock_in != '' ORDER BY l.id DESC LIMIT 1",
                        (worker_id,))

    def totals(self, start: str, end: str, worker_id: int | None = None) -> list[dict]:
        sql = ("SELECT w.id AS worker_id, w.name AS worker_name, w.pay_rate, w.tg_user_id, "
               "COUNT(l.id) AS entries, COALESCE(SUM(l.hours), 0) AS hours, "
               "COALESCE(SUM(l.miles_to + l.miles_from), 0) AS miles "
               "FROM workers w LEFT JOIN work_log l ON l.worker_id = w.id AND l.date >= ? AND l.date <= ? ")
        args: list = [start, end]
        if worker_id:
            sql += "WHERE w.id = ? "
            args.append(worker_id)
        else:
            sql += "WHERE w.active = 1 OR l.id IS NOT NULL "
        return self.q(sql + "GROUP BY w.id ORDER BY w.name COLLATE NOCASE", args)
