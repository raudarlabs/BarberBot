# Barber Style Bot

A Telegram bot for barbershops with two features:
- **AI Hairstyle Recommendations** — customers send a photo and get 6 personalized hairstyle options generated on their actual photo
- **Barber Games** — a Telegram Mini App with 5 games customers can play while waiting, with monthly leaderboards and prizes

---

## Where things run

- **Vercel project `barberbot`** (https://barber-psi-ochre.vercel.app) serves everything:
  the games (`public/`), the arcade API (`api/*.py`) and the **live Telegram bot**
  `@custom_true_bot`, whose webhook is `/api/webhook`. Deploying replaces all of it at once,
  so never deploy a tree without `api/webhook.py`.
- The bot code is `bot.py` + `booking.py`, `menu.py`, `reminders.py`, `voice.py`, `texts.py`.
  `api/webhook.py` handles each Telegram update with a fresh Application; conversation state
  lives in the database (`ptb_persistence.py`). Visit reminders run from Vercel Cron every
  30 minutes, UTC 4–18 only (`api/cron_reminders.py`, `CRON_SECRET`; no night runs, so Neon sleeps). `python bot.py` still runs the same bot
  in polling mode for local development (stop the webhook first or use a test bot).
- Data: Neon Postgres `barber-games-db` (`DATABASE_URL`).
- Booking needs `ALTEGIO_PARTNER_TOKEN` plus `ALTEGIO_CLIENT_ID` and `ALTEGIO_CLIENT_SECRET` (OAuth
  application token) in Vercel — or, until 30 Dec 2026 only, the legacy `ALTEGIO_USER_TOKEN`; while
  they are empty, booking and reminders are switched off and the rest of the bot works.

## Architecture

```
Barber/
  bot.py               # Telegram bot (polling, runs on any server)
  config.py            # Environment config and message templates
  openai_service.py    # Grok Vision analysis + OpenAI image generation
  api/                 # Vercel Python functions (stdlib only)
    session.py         # POST /api/session      start a server-timed run
    score.py           # POST /api/score        submit a run (anti-cheat checks)
    leaderboard.py     # GET  /api/leaderboard  monthly / all-time board, ?month= history (top 10)
    summary.py         # GET  /api/summary      hub data: month leaders, my bests, my prize codes
    prize.py           # GET/POST /api/prize    staff: check / hand out a prize code (ARCADE_ADMIN_KEY)
    idea.py            # POST/GET /api/idea     game ideas from players (form hidden: IDEAS_ENABLED)
    _tg.py             # Telegram initData signature check (+ failure reason for logs)
    _games.py          # per-game score limits, Kyiv-month keys, prize codes
    _kv.py             # store: Neon Postgres (DATABASE_URL) > Upstash > in-memory (dev)
    _http.py           # request/response plumbing
  public/
    index.html         # Barber Games hub (Telegram Mini App)
    prize.html         # staff page: verify and hand out monthly prizes
    ideas.html         # staff page: read game ideas
    arcade/            # engine, UI, i18n (uk/en) and games/*.js
  dev_server.py        # local server: public/ + /api with in-memory store
  tests/test_api.py    # API tests
  tests/test_store_pg.py  # Postgres store vs in-memory reference (needs ARCADE_TEST_DATABASE_URL)
  tests/sim.mjs        # headless bot play + fuzz: checks anti-cheat limits and screen sizes
```

## Barber Games (Mini App)

Five games in one hub, styled after the shop's new look (warm black wall, wine-red paint, dusty pink):

| Game | Mechanic | Scoring |
|------|----------|---------|
| Фенікс | one-tap flight between barber poles | +1 per pole, +2 golden comb |
| Фейдзілла | stop the clipper inside the gold band | perfect 10 (+streak), clean 6, okay 3; 3 lives |
| Бородоріз | swipe to slice beard tufts, avoid lotion | +1 tuft, +5 golden, combo bonus; 3 lives |
| Пітон | classic snake, full-screen, swipe to turn | +10 food, +30 golden comb |
| Прораб | falling-blocks puzzle | 10/30/50/80 per 1–4 rows × level |

Shared engine: crisp canvas at device pixel ratio, fixed-step loop, auto-pause when Telegram
is minimised, synth sound with mute, haptics, Telegram back button, safe areas.

### Leaderboard and anti-cheat
- The player is identified by Telegram `initData`, verified on the server with the bot token.
  No typed-in names.
- Each run gets a one-time session token; the server measures run time and rejects scores above
  what the game allows per second (`api/_games.py`, keep in sync with `public/arcade/games/*.js`).
- Each player's **best** score is kept per game on a monthly board (Kyiv time, resets on the 1st)
  and an all-time board. Month boards are never deleted: History shows each month's top 10.
  Session starts are rate-limited per player. Limits were tuned with `tests/sim.mjs`.
- The #1 of every game each month sees a prize code in the hub; staff check and hand it out on
  `/prize.html` (also shows how long the record run took, to spot fakes).
- Mini Apps opened from a reply-keyboard button get no `initData` (401 `no_init_data` in the
  logs), so open the arcade from an inline button, the chat menu button or a `startapp` link.

## Online booking & reminders (Altegio)

```
Barber/
  booking.py           # in-chat booking conversation (buttons + voice)
  reminders.py         # 24 h / 2 h visit reminders (JobQueue), confirm button
  altegio.py           # Altegio REST client + free-slot maths
  altegio_fixture.py   # fake Altegio server over fixtures/altegio.json (ALTEGIO_MOCK=1, tests)
  linkstore.py         # phone <-> Telegram chat links (Upstash Redis via api/_kv.py)
  voice.py             # voice note -> text -> booking intent (OpenAI)
  menu.py              # bottom menu and its screens (games, prices, contacts, my visits)
  texts.py             # Ukrainian copy for the menu, booking and reminders
  tests/test_altegio.py, test_booking.py, test_reminders.py, test_voice.py, test_menu.py, fakes.py
```

### Main menu (bottom keyboard, Ukrainian)

| Button | What it does |
|--------|--------------|
| 📅 Записатися | booking flow below |
| 👤 Мій запис | next 30 days of visits (found by the shared phone) with ✅ Буду / 🔁 Перенести |
| ✂️ Підібрати стрижку | asks for a selfie → the existing AI hairstyle flow |
| 🎮 Ігри | inline buttons: the whole arcade + one per game (`ARCADE_WEBAPP_URL?game=dryer\|fade\|beard\|snake\|blocks`) |
| 💈 Послуги й ціни | barber → their services and prices from Altegio → "Записатися до …" |
| 📍 Контакти | address, hours, phone, map and Instagram from `config.SHOP` (mirrors the website's `src/data/site.ts`) |

The chat menu button (left of the message field) stays "Записатись" → the Altegio online-booking
page, as on the live bot today; `CHAT_MENU_BUTTON=arcade` puts the games there instead.
The arcade is only ever opened from inline buttons or the chat menu button (a reply-keyboard
web_app launch gets no initData, which the leaderboard needs). Old keyboards' "Play" and
"Choose Hair Style" buttons still work. Pressing a menu button in the middle of a booking ends
the booking and opens that screen.

| Command | Description |
|---------|-------------|
| `/book`, "📅 Записатися" button, or a voice note | Book a visit in Altegio |
| `/stop_reminders` | Forget my phone, stop visit reminders |

Needs the JobQueue extra: `python-telegram-bot[job-queue]==21.6`.

```bash
ALTEGIO_MOCK=1 python bot.py  # booking + reminders against the fixture (needs TELEGRAM_BOT_TOKEN)
```

### Booking flow
`📅 Записатися`, `/book` or a voice note:

1. **Location**: skipped when only one is configured.
2. **Barber**: the ones Altegio shows for online booking, in Altegio's order.
3. **Service**: that barber's own services and prices (each barber has a personal category).
4. **Day**: a month calendar (◀ ▶ between months, up to `BOOKING_DAYS_AHEAD` = 60 days): free days
   are numbers, the rest dots. It opens on the first month that has free days.
5. **Time**: start times where the whole service fits, every 15 min, at least 30 min from now.
6. **Phone**: the client taps "📱 Поділитися номером" (only their own contact is accepted).
   The number is remembered, so next time this step is skipped.
7. **Confirm** → appointment created in Altegio (comment "Запис через Telegram-бот").
   If someone took the slot meanwhile, the bot shows the free times again.

**Voice.** A voice note at any step, e.g. *«до Ігоря на завтра о третій, стрижка бороди»*, is
transcribed (`gpt-4o-mini-transcribe`), the barber, service, day and time are extracted
(`gpt-4o-mini`, JSON mode, barber ids only from Altegio's list), and the bot jumps to the first
step still missing ("15:00 зайнято" → free times; "ввечері" → only evening times). A follow-up
voice note keeps what was already chosen. The client still confirms with a button and shares
the phone with the contact button, so a misheard phrase never books anything. Voice is on when
`OPENAI_API_KEY` is set; `VOICE_BOOKING=0` turns it off. Voice notes go to OpenAI, like the
photos already do for hairstyle suggestions.

### "Time for a haircut" (comeback.py)
With `COMEBACK_ENABLED=1`, once a day (12:00–20:00 Kyiv, inside the 10-minute cron) the bot invites
clients who are due again: **each client's own rhythm**, the median gap between their recent visits
(14–60 days; 30 for a single known visit). Message: "Минулого разу ви були у майстра Ігор Халай
15 жовтня" with **🔁 Повторити: Ігор · Чоловіча стрижка** (opens the calendar for the same barber and
service), **👥 Інший майстер або послуга**, **🔕 Не нагадувати**. Only within 14 days after the due
day (so switching it on does not message everyone who has been gone for months), not with an
upcoming booking, once per visit, at most once per chat in 3 weeks; `/stop_reminders` stops it too.
If the barber left, the invitation offers any barber.

### 🔁 Як минулого разу
A menu button: the client's latest visit (remembered from bookings and the daily pass, else found
in the last 3 months of Altegio by phone) → same barber and service → calendar.

### ⚡ Вільно сьогодні (free_windows.py)
A menu button: for every barber their «Чоловіча стрижка» (`FREE_WINDOWS_SERVICE`), the next 3 free
times from Altegio's online booking, at least 30 minutes ahead, sorted by time («15:00 · Віктор»).
From 19:00, or when today is full, tomorrow is shown. A tap re-checks the slot and goes straight to
phone / confirmation; if it was taken meanwhile, that barber's other times are shown.
**🔔 Надсилати вільні вікна щоранку** subscribes the chat: at 10:00 Kyiv (inside the 10-minute
cron) subscribers get today's free windows, only when there are any. A chat that blocked the bot
is unsubscribed.

### Booking funnel (dashboard → «Бот»)
Every booking dialog records how far it got: started → barber → service → day → time → phone →
booked, once per step per dialog (shortcuts count the steps they skip; moving a visit is not
counted). Counters `stats:bot:funnel_<step>` (today / 7 days / month / all); the dashboard shows
the «Воронка запису» card with % of started dialogs.

### No phone = invisible to the bot
A visit typed into Altegio with only a name has no phone, so the bot cannot remind the client or
show it in «Мій запис». «Мій запис» now says so when it finds nothing (with the shop phone, which
Telegram makes tappable), and the 21:00 admin report adds **📵 Завтра без телефону в записі**: tomorrow's
visits (with services) whose client has no phone, so the admin can add the number in time.

### 📅 Додати в календар (visit_calendar.py)
After a booking or a move the summary gets **📅 Додати в календар**, and so does every visit in
«Мій запис». It sends a `.ics` file (iPhone / Android open it in the phone's calendar, with a 2-hour
alert) and, on the same message, a Google Calendar link. The visit is read from Altegio at that
moment, so a moved visit gets its new time; only the chat the visit is linked to can get it.

### AI haircut → booking
Each of the 6 AI haircut photos has **✂️ Записатися на цю стрижку**: a normal booking whose summary
and Altegio comment carry the haircut, and the photo goes to the barber (if linked) and the shop chat.

The day picker asks Altegio's `/book_dates` once per calendar month in the window: that endpoint
answers a single month (the widget's calendar), so asking once showed only the current month.

### Reminders
Altegio has no webhooks, so a JobQueue job polls every `REMINDER_INTERVAL` seconds (default
600). For each location it lists the next 24 h of appointments and sends, once per visit time:

- **24 h before** (window 24 h … 3 h): "Нагадуємо: завтра о 15:00 …" with **✅ Буду** / **🔁 Перенести**
- **2 h before** (window 2 h … 0)

✅ Буду sets the Altegio attendance to *confirmed* (2). 🔁 Перенести opens the day/time picker for
the same barber and service and moves the existing appointment (PUT, full body). Buttons only
work in the chat the appointment is linked to. A moved visit gets reminded again for its new time.

The client's chat is found from the appointment (if booked or reminded in the bot), else from the
client's phone in Altegio matched against numbers shared via the contact button. Clients who
never shared their number in the bot get no Telegram reminder; Altegio's own SMS reminders are
untouched. `/stop_reminders` forgets the chat's number and stops all reminders to it.

Links live in the arcade's store under `bb:*` keys (see `linkstore.py`, via `api/_kv.py`):
Neon Postgres when `DATABASE_URL` is set (table `arcade_kv`), else Upstash. The bot runs outside
Vercel (Vercel only deploys `api/` and `public/`), so put the same Neon `DATABASE_URL` into the
bot's own `.env`. Without it the bot keeps links in memory, and they are lost on restart.

### Configuration

```env
ALTEGIO_PARTNER_TOKEN=...          # developer (partner) token
ALTEGIO_CLIENT_ID=...              # OAuth application (Developer Hub → the app → API Access)
ALTEGIO_CLIENT_SECRET=...          # shown once when issued; reissuing invalidates the old one
# ALTEGIO_USER_TOKEN=...           # legacy user token — stops working on 30 Dec 2026
ALTEGIO_LOCATION_IDS=297851        # comma-separated, shown in this order
# ALTEGIO_LOCATION_NAMES=297851=вул. Володимира Великого, 75;708761=вул. Гагаріна, 29/2
# ALTEGIO_TZ=Europe/Kyiv
# REMINDER_INTERVAL=600
# ALTEGIO_MOCK=1                   # no tokens: run against fixtures/altegio.json
# VOICE_BOOKING=0                  # turn voice booking off
# BOOKING_DAYS_AHEAD=60            # how far ahead the calendar goes (Altegio's online-booking horizon still applies)
# COMEBACK_ENABLED=1               # "time for a haircut" invitations a month after the last visit (off by default)
# COMEBACK_DAYS=30                 # invitation interval for clients with a single known visit
# CHAT_MENU_BUTTON=booking         # button left of the message field: booking (default) | arcade | none
# BOOKING_WIDGET_URL=https://n308628.alteg.io/company/297851/personal/menu?o=
# CHAT_MENU_BOOKING_TEXT=Записатись
DATABASE_URL=postgres://...        # same Neon DB as the arcade, so phone links survive restarts
```

Without both Altegio tokens booking and reminders are **off** (the button answers "недоступний"),
unless `ALTEGIO_MOCK=1`, which books into an in-memory fake and marks every message
"🧪 Тестовий режим". Never set `ALTEGIO_MOCK` on the production bot.

Location ids: 297851 = вул. Володимира Великого 75, 708761 = вул. Гагаріна 29/2,
1367275 = вул. Смілянська 2. As of Nov 2026 only 297851 has a full team in Altegio
(708761 has one barber, 1367275 a placeholder), so the default is 297851 only.

### Getting the Altegio tokens

Every API call sends `Authorization: Bearer <partner token>, User <access token>`.

**From 30 Dec 2026 (OAuth, what the bot uses):** the access token is an *application token* —
`POST https://api.alteg.io/oauth/token` with HTTP Basic `client_id:client_secret` and
`grant_type=client_credentials` → `access_token`, valid one hour, no refresh token. `altegio.AppToken`
requests it, keeps it in memory and in the store (`bb:altegio:oauth`) so cold starts reuse it, and
on a 401 fetches a new one and retries once. Set it up with `bash scripts/altegio_oauth_setup.sh`
(asks for the Client ID / Secret, checks them, writes them to Vercel), then redeploy. The app must
be connected to the location and have access to appointments, clients, finances and analytics
under **API Access**. Docs: developer.alteg.io → b2b-v1 → marketplace-oauth.

**Before that (legacy user token):**

1. **Partner token**: sign up for an Altegio developer account at
   [developer.alteg.io](https://developer.alteg.io) and copy the partner token from the account.
2. **User token**: the bot acts as a business user of the shop. Either install your app on the
   location in the Altegio Marketplace and use its system user, or sign in as a dedicated staff
   user (not the owner) to get its user token — Altegio's auth endpoint takes the user's login
   and password with the partner token and returns `user_token`; check the current "Authorization"
   page of the docs for the exact call.
3. Give that user the least access that works: view and create appointments (`record_form_access`,
   `edit_records_access`), read clients (for reminder phone lookup), on each location the bot uses.
4. Put both tokens in the bot's `.env`, restart, then smoke-test reads first: open `/book` and
   walk to the time picker without confirming.

The REST paths are taken from Altegio's API catalog and kept in one class
(`HttpAltegioClient` in `altegio.py`). The fixture mirrors the shapes we expect; the first live
run should check the barber list, services (price and duration), time picker and one test
booking made with the shop's OK. Service duration comes from Altegio; if a service has none,
the bot assumes 60 min, and Altegio rejects any overlap (`save_if_busy: false`).

## Setup

```bash
pip install -r requirements.txt
```

`.env` for the bot:

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
XAI_API_KEY=your_xai_api_key
OPENAI_API_KEY=your_openai_api_key
ARCADE_WEBAPP_URL=https://your-project.vercel.app/
```

| Key | Where to get it |
|-----|----------------|
| `TELEGRAM_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) on Telegram |
| `XAI_API_KEY` | [console.x.ai](https://console.x.ai) |
| `OPENAI_API_KEY` | [platform.openai.com](https://platform.openai.com) |

## Deploy the arcade to Vercel

1. Import the repo in Vercel with **Root Directory = `Barber`**. `vercel.json` serves `public/`
   as the site; `api/*.py` become Python functions.
2. Storage → connect a **Neon** Postgres database (sets `DATABASE_URL`; tables are created on
   first use). Upstash Redis (`UPSTASH_REDIS_REST_URL`/`TOKEN`) also works.
3. Settings → Environment Variables → add **`TELEGRAM_BOT_TOKEN`** (same bot that opens the arcade;
   needed to verify players) and **`ARCADE_ADMIN_KEY`** (staff pages). Never set `ARCADE_DEV` in Vercel.
4. Set `ARCADE_WEBAPP_URL` in the bot's `.env` to the deployment URL and restart the bot.

## Local development

```bash
python dev_server.py          # http://localhost:8787 — in-memory store, plays as "Dev Player"
python -m unittest discover -s tests
```

## Run the Bot

```bash
python bot.py
```

---

## Bot Commands

| Command | Description |
|---------|-------------|
| `/start` | Show welcome message and main menu |
| `/help` | Show usage instructions |
| Send a photo | Trigger AI hairstyle analysis |
| "Choose Hair Style" button | Prompt for photo |
| "Play" button / menu button | Open Barber Games |

---

## Tech Stack

| Component | Technology |
|-----------|-----------|
| Telegram bot | python-telegram-bot 21.6, polling mode |
| Vision analysis | Grok Vision (`grok-4-1-fast-non-reasoning`) via xAI API |
| Image generation | OpenAI `gpt-image-1` (photo editing) |
| Games | HTML5 Canvas, vanilla JS modules, Telegram WebApp API |
| Leaderboard API | Vercel serverless Python functions (stdlib) |
| Score storage | Neon Postgres via HTTP (stdlib), Upstash Redis as fallback |
| Hosting | Vercel (free tier) |
