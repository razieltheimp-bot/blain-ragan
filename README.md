# Studio Calendar CRM

A monthly-calendar CRM for a photography studio, with a Telegram bot for the team.

- **Calendar**: every shoot on a month grid, colour-coded by status (inquiry → booked → shot → editing → delivered). Drag a shoot to another day to reschedule.
- **Clients**: contact details, notes, and shoot history. Each booking has a **"What the client wants"** field for shot lists, looks and must-haves.
- **Telegram, both ways**: changes made in the app are pushed to the team's chats, and the team can add and update shoots from Telegram. Open browsers update live.
- **Permanent calendar link**: every approved chat gets its own link and a **Calendar** button next to the message box, so they can open the calendar and edit bookings without a password.
- **Hours & mileage**: each worker logs hours and miles to and from each site, from Telegram or the app. Totals are added up per week (Mon–Sun) and per month. Each worker gets their totals in Telegram at the end of every week and month, and managers get the team totals. Everything can be exported as CSV for payroll.

It needs only Python 3.10+, with nothing to install. Data lives in a single SQLite file under `data/`.

## Run it

```powershell
python run.py
```

Open http://localhost:8000. On the first visit you choose the studio name and an **owner password**.

Run the tests with `python -m unittest discover tests`.

## Connect the Telegram bot

1. In Telegram, message **@BotFather**, send `/newbot`, and copy the token it gives you.
   Use a bot made just for the studio: on connect, the app takes the bot over (it clears any webhook and sets its command menu).
2. In the app, open **☰ → Settings → Telegram bot**, paste the token, and press **Save token**.
3. Each team member opens the bot in Telegram and presses **Start**. They appear under **Settings → Who's connected**. Press **Approve**.
   You can also add the bot to a group chat and approve the group.
4. Approved chats receive booking updates. Tick **Manager** on the chats that should also get everyone's weekly and monthly hours and miles.

## The permanent calendar link

Phones can only open the calendar if the app is reachable on the internet at an **https://** address. Put that address in **Settings → Calendar link**. After that:

- Each approved chat gets its own link (`https://your-address/c/<secret>`). The bot sends and pins it, and adds a **Calendar** button next to the chat's message box. Inside Telegram it opens as a mini app.
- `/calendar` in the bot sends the link again at any time.
- The link doesn't expire. **Reset link** gives a chat a new one and stops the old one immediately. **Remove access** turns it off.
- Anyone holding a link can edit the calendar, so treat links like keys. People with a link can't see Settings or other people's pay rates.

The link uses the address you enter, so it only stays permanent if that address stays the same. Ways to get a stable https address:

| Option | Cost | Notes |
|---|---|---|
| **Cloudflare Tunnel with your own domain** (`cloudflared`, a "named tunnel") | Free, plus a domain (~$10/yr) | Runs on the studio PC, which must stay on. Fixed address such as `calendar.yourstudio.com`. |
| **Small cloud server** (Railway, Fly.io, Render with a disk, any VPS) | ~$5/mo | Always on. Needs **persistent storage** for `data/`, or bookings are lost on redeploy. Start command: `python run.py`. |
| Quick test: `cloudflared tunnel --url http://localhost:8000` | Free | Gives a random `trycloudflare.com` address that **changes every restart**, so links break. Use it for testing only. |

If the address ever changes, update it in Settings. Everyone's Calendar button updates automatically, and `/calendar` gives them the new link.

## Bot commands

| Command | What it does |
|---|---|
| `/calendar` | Your permanent calendar link |
| `/today` `/tomorrow` `/week` `/month` `/upcoming` | What's booked |
| `/show 12` · `/find jane` | Details of booking #12 · search |
| `/new 12/14 2pm Jane Doe \| Newborn \| Studio A \| 450` | Add a shoot (only the date and name are required) |
| `/status 12 shot` · `/move 12 12/20 3pm` · `/cancel 12` | Change status · reschedule · cancel |
| `/wants 12 golden hour, family + dog` | Add to what the client wants |
| `/note 12 bring reflector` · `/paid 12` | Studio note · mark deposit paid |
| `/in 12` … `/out` | Clock in for booking #12, then clock out; the hours are added for you |
| `/hours 12 4.5` · `/hours 4.5` | Set hours for booking #12 · for today |
| `/miles 12 18 22` · `/miles 18 22` · `/miles 15` | 18 mi there and 22 back for #12 · for today · 15 each way |
| `/mytime` | Your hours and miles this week and this month |
| `/team` | Everyone's totals (manager chats only) |

Booking messages have buttons (Booked / Shot / Editing / Delivered / Deposit paid / Cancel) so you can update status with one tap.
A daily agenda is sent each morning (time set in Settings). Weekly totals go out Sunday evening and monthly totals on the last day of the month (time set in Settings).

## Optional `.env`

Copy `.env.example` to `.env`. Every setting can also be changed in the app.

```
STUDIO_TELEGRAM_TOKEN=123456:ABC...
STUDIO_PUBLIC_URL=https://calendar.yourstudio.com
STUDIO_OWNER_PASSWORD=choose-a-long-one     # only used on first run
STUDIO_ALLOWED_CHATS=123456789,-100987654   # pre-approved chat ids
STUDIO_DIGEST_TIME=08:00
PORT=8000
STUDIO_DATA_DIR=./data
```

## Files

```
run.py                 start the server
studio/db.py           SQLite tables and queries
studio/service.py      every change goes through here (log, live update, Telegram push)
studio/telegram_bot.py bot commands, buttons, links, daily and weekly/monthly summaries
studio/server.py       web server, sign-in, API
static/                the calendar app (HTML/CSS/JS, no build step)
tests/                 offline tests (fake Telegram)
```

Back up `data/studio.db` to keep everything safe.
