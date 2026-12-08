"""Offline tests: the bot talks to a fake Telegram, the database is in memory.
Run:  python -m unittest discover tests"""
import unittest
from datetime import date, datetime, timedelta

from studio.db import DB
from studio.service import Studio
from studio.telegram_bot import TelegramBot, parse_date, parse_time

OWNER_CHAT = "111"
STAFF_CHAT = "222"


class FakeBot(TelegramBot):
    """Records what would be sent instead of calling Telegram."""

    def __init__(self, studio):
        super().__init__(studio)
        self.sent, self.calls = [], []
        self.token, self.connected = "test", True
        self._mid = 0

    def call(self, method, http_timeout=15, token=None, **params):
        self.calls.append((method, params))
        if method == "sendMessage":
            self.sent.append((str(params["chat_id"]), params["text"], params.get("reply_markup")))
            self._mid += 1
            return {"message_id": self._mid}
        return True

    def broadcast(self, text, booking_id=None, skip_chat=None):  # synchronous for tests
        for cid in self.db.notify_chat_ids():
            if cid != str(skip_chat):
                self.send(cid, text, booking_id)


def msg(chat, text, user_id=None, name="Ana"):
    uid = int(user_id or chat)
    return {"update_id": 1, "message": {"chat": {"id": int(chat), "type": "private", "first_name": name},
                                        "from": {"id": uid, "first_name": name}, "text": text}}


class BotTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.studio = Studio(self.db)
        self.bot = FakeBot(self.studio)
        self.studio.bot = self.bot
        self.db.approve_chat_ids([OWNER_CHAT, STAFF_CHAT])

    def last(self, chat):
        return [t for c, t, _ in self.bot.sent if c == chat][-1]

    def say(self, chat, text, **kw):
        self.bot._handle(msg(chat, text, **kw))
        return self.last(chat)

    # ---- parsing ----
    def test_parse_time(self):
        self.assertEqual(parse_time("2pm"), "14:00")
        self.assertEqual(parse_time("2:30pm"), "14:30")
        self.assertEqual(parse_time("12am"), "00:00")
        self.assertEqual(parse_time("09:15"), "09:15")
        self.assertIsNone(parse_time("450"))
        self.assertIsNone(parse_time("Jane"))

    def test_parse_date(self):
        today = date(2026, 12, 7)  # a Monday
        self.assertEqual(parse_date("tomorrow", today), date(2026, 12, 8))
        self.assertEqual(parse_date("fri", today), date(2026, 12, 11))
        self.assertEqual(parse_date("mon", today), date(2026, 12, 14))  # next Monday, not today
        self.assertEqual(parse_date("1/5", today), date(2027, 1, 5))
        self.assertEqual(parse_date("2026-12-20", today), date(2026, 12, 20))

    # ---- access ----
    def test_unapproved_chat_is_told_its_id(self):
        out = self.say("999", "/today")
        self.assertIn("isn't approved", out)
        self.assertIn("999", out)
        self.assertFalse(self.db.is_approved("999"))

    # ---- bookings from Telegram ----
    def test_new_booking_and_push_to_other_chat(self):
        d = (date.today() + timedelta(days=3)).isoformat()
        out = self.say(STAFF_CHAT, f"/new {d} 2pm Jane Doe | newborn | Studio A | $450")
        self.assertIn("Booked", out)
        b = self.db.list_bookings(d, d)[0]
        self.assertEqual((b["client_name"], b["shoot_type"], b["start_time"], b["price"]),
                         ("Jane Doe", "Newborn", "14:00", 450))
        # the owner chat got a push; the sender didn't get a duplicate
        self.assertIn("New booking", self.last(OWNER_CHAT))
        self.assertEqual(sum(1 for c, t, _ in self.bot.sent if c == STAFF_CHAT and "New booking" in t), 0)

    def test_status_move_note_wants_paid(self):
        b = self.studio.create_booking({"date": date.today().isoformat(), "client_name": "Lee", "deposit": 100})
        bid = b["id"]
        self.say(STAFF_CHAT, f"/status {bid} edit")
        self.assertEqual(self.db.get_booking(bid)["status"], "editing")
        self.say(STAFF_CHAT, f"/move {bid} 2027-01-03 3:30pm")
        nb = self.db.get_booking(bid)
        self.assertEqual((nb["date"], nb["start_time"]), ("2027-01-03", "15:30"))
        self.say(STAFF_CHAT, f"/wants {bid} golden hour, family + dog")
        self.assertIn("golden hour", self.db.get_booking(bid)["requests"])
        self.say(STAFF_CHAT, f"/note {bid} bring reflector")
        self.assertIn("bring reflector", self.db.get_booking(bid)["notes"])
        self.say(STAFF_CHAT, f"/paid {bid}")
        self.assertEqual(self.db.get_booking(bid)["deposit_paid"], 1)
        self.assertIn("Client wants", self.say(STAFF_CHAT, f"/show {bid}"))

    def test_status_button(self):
        b = self.studio.create_booking({"date": date.today().isoformat(), "client_name": "Kim"})
        self.bot._handle({"update_id": 2, "callback_query": {
            "id": "cb1", "data": f"st:{b['id']}:shot", "from": {"id": 222, "first_name": "Ana"},
            "message": {"message_id": 5, "chat": {"id": 222}}}})
        self.assertEqual(self.db.get_booking(b["id"])["status"], "shot")
        self.assertTrue(any(m == "editMessageText" for m, _ in self.bot.calls))

    def test_bad_input_gets_friendly_error(self):
        self.assertIn("⚠️", self.say(STAFF_CHAT, "/status 9999 shot"))
        self.assertIn("⚠️", self.say(STAFF_CHAT, "/new someday Jane"))
        self.assertIn("⚠️", self.say(STAFF_CHAT, "/bogus"))

    # ---- calendar links ----
    def test_calendar_link(self):
        self.assertIn("isn't ready", self.say(STAFF_CHAT, "/calendar"))
        self.db.set_setting("public_url", "https://studio.example.com")
        out = self.say(STAFF_CHAT, "/calendar")
        token = self.db.get_chat(STAFF_CHAT)["link_token"]
        self.assertIn(f"https://studio.example.com/c/{token}", out)
        _, _, markup = self.bot.sent[-1]
        self.assertIn("web_app", markup["inline_keyboard"][0][0])
        menu = [p for m, p in self.bot.calls if m == "setChatMenuButton"][-1]
        self.assertEqual(menu["menu_button"]["type"], "web_app")
        # a reset makes the old token useless
        self.db.reset_chat_token(STAFF_CHAT)
        self.assertIsNone(self.db.chat_by_token(token))

    # ---- hours & miles ----
    def test_hours_and_miles(self):
        b = self.studio.create_booking({"date": date.today().isoformat(), "client_name": "Ray"})
        bid = b["id"]
        self.say(STAFF_CHAT, f"/miles {bid} 18 22")
        self.say(STAFF_CHAT, f"/hours {bid} 4.5")
        rows = self.db.entries_for_booking(bid)
        self.assertEqual(len(rows), 1)  # one entry per person per shoot
        self.assertEqual((rows[0]["hours"], rows[0]["miles_to"], rows[0]["miles_from"]), (4.5, 18, 22))
        self.say(STAFF_CHAT, "/miles 10")  # general, same distance each way
        self.say(STAFF_CHAT, "/hours 2")
        out = self.say(STAFF_CHAT, "/mytime")
        self.assertIn("6.5 hours", out)
        self.assertIn("60 miles", out)

    def test_clock_in_out(self):
        self.say(STAFF_CHAT, "/in")
        self.assertIn("already clocked in", self.say(STAFF_CHAT, "/in"))
        w = self.db.worker_for_tg(STAFF_CHAT)
        e = self.db.open_clock(w["id"])
        # pretend they started 2 hours ago
        self.db.update_entry(e["id"], {"clock_in": (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds")})
        out = self.say(STAFF_CHAT, "/out")
        self.assertIn("Clocked out", out)
        self.assertAlmostEqual(self.db.get_entry(e["id"])["hours"], 2, places=1)
        self.assertIsNone(self.db.open_clock(w["id"]))

    def test_team_is_manager_only(self):
        self.assertIn("managers", self.say(STAFF_CHAT, "/team"))
        self.db.update_chat(OWNER_CHAT, manager=1)
        self.say(STAFF_CHAT, "/hours 3")
        self.assertIn("Total: 3 h", self.say(OWNER_CHAT, "/team"))

    def test_end_of_week_and_month_summaries(self):
        self.db.update_chat(OWNER_CHAT, manager=1)
        sunday = date(2027, 1, 31)  # a Sunday that's also the last day of the month
        w = self.db.ensure_worker_for_tg(STAFF_CHAT, "Ana")
        self.db.create_entry({"worker_id": w["id"], "date": "2027-01-29", "hours": 5, "miles_to": 12, "miles_from": 12})
        self.db.create_entry({"worker_id": w["id"], "date": "2027-01-04", "hours": 3})
        self.bot.sent.clear()
        self.bot._summaries(datetime(2027, 1, 31, 18, 5))
        staff = [t for c, t, _ in self.bot.sent if c == STAFF_CHAT]
        owner = [t for c, t, _ in self.bot.sent if c == OWNER_CHAT]
        self.assertTrue(any("Week totals" in t and "5 hours" in t and "24 miles" in t for t in staff))
        self.assertTrue(any("January totals" in t and "8 hours" in t for t in staff))
        self.assertTrue(any("Week totals" in t and "team" in t for t in owner))
        # only once per day
        self.bot.sent.clear()
        self.bot._summaries(datetime(2027, 1, 31, 19, 0))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(sunday.weekday(), 6)


if __name__ == "__main__":
    unittest.main()
