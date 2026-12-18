"""
Client bonuses in the bot: «🎁 Бонуси» — bring a friend and the birthday gift.

Bonuses (bb:bonus:<chat>, a list of {"kind", "pct", "why", "until", "at"}):
- The best active one is applied when the client books through the bot: it is written into the
  Altegio comment of the visit («🎁 Знижка −10%: …») and into the admin notification, and the admin
  gives the discount at the till. One bonus per visit; if the client cancels that visit in the bot,
  the bonus comes back (bb:bonus:used:<appointment>).

Bring a friend (owner's choice: −10% to both):
- Every client has a personal link t.me/custom_true_bot?start=ref_<code> («📤 Надіслати другові»).
- A newcomer who opens it is tied to the inviter (bb:ref:by:<friend>) and gets −10% on the first visit
  (60 days). When the friend books through the bot for the first time, the inviter gets −10% on the
  next visit (90 days) and a message. Only people new to the bot count; nobody can invite himself.

Birthday (owner's choice: −15% for 7 days):
- Altegio has no birthdays on file, so the bot asks: «🎂 Вказати день народження» (ДД.ММ, set once;
  changes through the admin). On the day, at 10:xx Kyiv (the reminders cron), the client gets a greeting
  and −15% for 7 days. Only for dates given at least 14 days earlier (no "my birthday is today" trick);
  clients who pressed «🔕 Не надсилати оголошення» get no greeting.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from typing import List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, ConversationHandler, MessageHandler, filters

import admin_notify
import texts as T

logger = logging.getLogger(__name__)
TZ = ZoneInfo("Europe/Kyiv")

BONUS = "bb:bonus:"          # + chat -> JSON list of active bonuses
USED = "bb:bonus:used:"      # + appointment id -> {"chat", "bonus"}: to give it back on cancel
REF_CODE = "bb:ref:code:"    # + code -> inviter chat
REF_MINE = "bb:ref:mine:"    # + chat -> his code
REF_BY = "bb:ref:by:"        # + friend chat -> inviter chat
REF_DONE = "bb:ref:done:"    # + friend chat -> "1": the inviter got his bonus
BDAYS = "bb:bdays"           # hash: chat -> {"d": "MM-DD", "set": ts}
BD_GREET = "bb:bdgreet:"     # + chat:year -> "1"
BD_DAY = "bb:bdday:"         # + date -> the daily pass ran
NEWS_OFF = "bb:newsoff:"     # broadcast.py's opt-out: no greetings either

REF_PCT, REF_FRIEND_DAYS, REF_INVITER_DAYS = 10, 60, 90
BD_PCT, BD_DAYS, BD_MIN_NOTICE = 15, 7, timedelta(days=14)
BD_HOURS = (10, 11)
BOT_URL = "https://t.me/custom_true_bot?start=ref_%s"
DATE = 0


def _now() -> datetime:
    return datetime.now(TZ)


async def _get(links, key):
    v = (await links._pipe(["GET", key]))[0]
    try:
        return json.loads(v) if v else None
    except ValueError:
        return None


# ------------------------------------------------------------------ bonuses

async def active(links, chat: int, now: Optional[datetime] = None) -> List[dict]:
    now = now or _now()
    items = await _get(links, BONUS + str(chat)) or []
    return [b for b in items if not b.get("until") or b["until"] > now.timestamp()]


async def add(links, chat: int, kind: str, pct: int, why: str, days: Optional[int] = None) -> dict:
    items = await active(links, chat)
    b = {"kind": kind, "pct": pct, "why": why, "at": int(time.time()),
         "until": int((_now() + timedelta(days=days)).timestamp()) if days else None}
    items.append(b)
    await links._pipe(["SET", BONUS + str(chat), json.dumps(items, ensure_ascii=False)])
    return b


async def best(links, chat: int) -> Optional[dict]:
    items = await active(links, chat)
    return max(items, key=lambda b: (b["pct"], -(b.get("until") or 10 ** 12))) if items else None


async def consume(links, chat: int, bonus: dict, appt_id: Optional[int] = None) -> None:
    items = await active(links, chat)
    for i, b in enumerate(items):
        if b.get("kind") == bonus.get("kind") and b.get("at") == bonus.get("at"):
            items.pop(i)
            break
    cmds = [["SET", BONUS + str(chat), json.dumps(items, ensure_ascii=False)]]
    if appt_id:
        cmds.append(["SET", USED + str(appt_id), json.dumps({"chat": chat, "bonus": bonus}, ensure_ascii=False),
                     "EX", 120 * 86400])
    await links._pipe(*cmds)


async def restore(links, appt_id: int) -> Optional[dict]:
    """The client cancelled a visit that used a bonus: give it back."""
    v = (await links._pipe(["GETDEL", USED + str(appt_id)]))[0]
    if not v:
        return None
    rec = json.loads(v)
    items = await active(links, rec["chat"])
    items.append(rec["bonus"])
    await links._pipe(["SET", BONUS + str(rec["chat"]), json.dumps(items, ensure_ascii=False)])
    return rec["bonus"]


def label(b: dict) -> str:
    until = (" (до %s)" % datetime.fromtimestamp(b["until"], TZ).strftime("%d.%m")) if b.get("until") else ""
    return "−%d%% — %s%s" % (b["pct"], b["why"], until)


def comment(b: dict) -> str:
    return "🎁 Знижка −%d%%: %s" % (b["pct"], b["why"])


# ------------------------------------------------------------------ bring a friend

async def ref_code(links, chat: int) -> str:
    code = (await links._pipe(["GET", REF_MINE + str(chat)]))[0]
    if code:
        return str(code)
    code = secrets.token_hex(3)
    await links._pipe(["SET", REF_MINE + str(chat), code], ["SET", REF_CODE + code, str(chat)])
    return code


async def attach(bot, links, friend: int, code: str, is_new: bool) -> Optional[int]:
    """/start ref_<code>: tie a newcomer to the inviter and give him −10% on the first visit."""
    inviter = (await links._pipe(["GET", REF_CODE + code]))[0]
    if not inviter or int(inviter) == friend or not is_new:
        return None
    if (await links._pipe(["SET", REF_BY + str(friend), str(inviter), "NX"]))[0] is None:
        return None  # already tied to someone
    await add(links, friend, "ref_friend", REF_PCT, "перший візит за запрошенням друга", REF_FRIEND_DAYS)
    await admin_notify.count_event("referral_joined")
    try:
        await bot.send_message(chat_id=friend, text=(
            "🎁 Вас запросив друг — даруємо −%d%% на перший візит (діє %d днів).\n"
            "Запишіться через бота: кнопка «📅 Записатися» внизу, знижка врахується автоматично." % (REF_PCT, REF_FRIEND_DAYS)))
        await bot.send_message(chat_id=int(inviter), text=(
            "👋 За вашим посиланням прийшла нова людина. Щойно вона запишеться через бота — "
            "ви отримаєте −%d%% на наступний візит." % REF_PCT))
    except TelegramError as e:
        logger.info("referral %s→%s: message failed: %s", inviter, friend, e)
    return int(inviter)


async def after_booking(bot, links, chat: int) -> Optional[int]:
    """A client booked through the bot: if he came by an invitation, reward the inviter (once)."""
    inviter = (await links._pipe(["GET", REF_BY + str(chat)]))[0]
    if not inviter:
        return None
    if (await links._pipe(["SET", REF_DONE + str(chat), "1", "NX"]))[0] is None:
        return None
    await add(links, int(inviter), "ref_inviter", REF_PCT, "за запрошеного друга", REF_INVITER_DAYS)
    await admin_notify.count_event("referral_booked")
    try:
        await bot.send_message(chat_id=int(inviter), text=(
            "🎉 Ваш друг записався! Вам −%d%% на наступний візит (діє %d днів) — запишіться через бота, "
            "і знижка врахується автоматично." % (REF_PCT, REF_INVITER_DAYS)))
    except TelegramError as e:
        logger.info("referral reward to %s: %s", inviter, e)
    return int(inviter)


# ------------------------------------------------------------------ birthday

def parse_day(text: str) -> Optional[str]:
    m = re.search(r"(\d{1,2})[./\- ](\d{1,2})", text or "")
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    try:
        date(2024, mo, d)  # a leap year: 29.02 is allowed
    except ValueError:
        return None
    return "%02d-%02d" % (mo, d)


async def birthday(links, chat: int) -> Optional[dict]:
    v = (await links._pipe(["HMGET", BDAYS, str(chat)]))[0][0]
    return json.loads(v) if v else None


def _today_keys(today: date) -> set:
    keys = {today.strftime("%m-%d")}
    if today.month == 2 and today.day == 28:
        try:
            date(today.year, 2, 29)
        except ValueError:
            keys.add("02-29")  # no 29 February this year: greet on the 28th
    return keys


async def run_birthdays(bot, links, now: Optional[datetime] = None) -> int:
    """Cron, 10:xx Kyiv once a day: greet today's birthdays and give −15% for 7 days."""
    now = now or _now()
    if not (BD_HOURS[0] <= now.hour < BD_HOURS[1]):
        return 0
    if (await links._pipe(["SET", BD_DAY + now.date().isoformat(), "1", "EX", 3 * 86400, "NX"]))[0] is None:
        return 0
    raw = (await links._pipe(["HGETALL", BDAYS]))[0] or []
    today = _today_keys(now.date())
    sent = 0
    for i in range(0, len(raw) - 1, 2):
        chat = int(raw[i])
        try:
            rec = json.loads(raw[i + 1])
        except ValueError:
            continue
        if rec.get("d") not in today or now.timestamp() - rec.get("set", 0) < BD_MIN_NOTICE.total_seconds():
            continue
        if (await links._pipe(["GET", NEWS_OFF + str(chat)]))[0]:
            continue
        if (await links._pipe(["SET", "%s%d:%d" % (BD_GREET, chat, now.year), "1", "EX", 400 * 86400, "NX"]))[0] is None:
            continue
        b = await add(links, chat, "birthday", BD_PCT, "подарунок на день народження", BD_DAYS)
        until = datetime.fromtimestamp(b["until"], TZ).strftime("%d.%m")
        try:
            await bot.send_message(chat_id=chat, text=(
                "🎂 З днем народження! Custom True дарує −%d%% на будь-яку послугу до %s.\n"
                "Записуйтесь через бота — знижка врахується автоматично." % (BD_PCT, until)),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📅 Записатися", callback_data="bk:new")]]))
            sent += 1
        except Forbidden:
            pass
        except TelegramError as e:
            logger.info("birthday greeting to %s failed: %s", chat, e)
    if sent:
        await admin_notify.count_event("birthday_greeted", sent)
    return sent


# ------------------------------------------------------------------ the «🎁 Бонуси» screen

async def screen(links, chat: int):
    items = await active(links, chat)
    code = await ref_code(links, chat)
    link = BOT_URL % code
    bd = await birthday(links, chat)
    lines = ["🎁 Бонуси Custom True", ""]
    if items:
        lines.append("Ваші знижки:")
        lines += ["• " + label(b) for b in sorted(items, key=lambda b: -b["pct"])]
        lines.append("Знижка врахується автоматично, коли записуєтесь через бота (одна на візит).")
    else:
        lines.append("Поки знижок немає — запросіть друга 👇")
    lines += ["", "👥 Приведи друга",
              "Надішліть другові своє посилання. Коли він запишеться через бота — −%d%% йому на перший візит "
              "і −%d%% вам на наступний." % (REF_PCT, REF_PCT), link, "",
              "🎂 День народження: %s" % ("%s.%s" % (bd["d"][3:], bd["d"][:2]) if bd else "не вказано"),
              "У свій день народження отримаєте −%d%% на %d днів." % (BD_PCT, BD_DAYS)]
    share = "https://t.me/share/url?url=%s&text=%s" % (
        quote(link, safe=""), quote("Записуйся в Custom True через цього бота — отримаєш −%d%% на перший візит" % REF_PCT, safe=""))
    rows = [[InlineKeyboardButton("📤 Надіслати другові", url=share)]]
    if not bd:
        rows.append([InlineKeyboardButton("🎂 Вказати день народження", callback_data="bd:set")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    links = context.application.bot_data.get("links")
    text, markup = await screen(links, update.effective_chat.id)
    await update.effective_chat.send_message(text, reply_markup=markup, disable_web_page_preview=True)


async def on_bd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    links = context.application.bot_data.get("links")
    bd = await birthday(links, update.effective_chat.id)
    if bd:
        await update.effective_chat.send_message("Дату вже вказано: %s.%s. Змінити її можна через адміністратора."
                                                 % (bd["d"][3:], bd["d"][:2]))
        return ConversationHandler.END
    await update.effective_chat.send_message("🎂 Напишіть дату народження у форматі ДД.ММ (рік не потрібен), наприклад 14.03.\n"
                                             "/cancel — скасувати")
    return DATE


async def on_bd_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = parse_day(update.message.text)
    if not d:
        await update.message.reply_text("Не зрозумів дату. Напишіть так: 14.03")
        return DATE
    links = context.application.bot_data.get("links")
    chat = update.effective_chat.id
    if await birthday(links, chat):
        return ConversationHandler.END
    await links._pipe(["HSET", BDAYS, str(chat), json.dumps({"d": d, "set": int(time.time())})])
    await update.message.reply_text("🎂 Записали: %s.%s. У цей день надішлемо подарунок — −%d%% на %d днів."
                                    % (d[3:], d[:2], BD_PCT, BD_DAYS),
                                    reply_markup=context.application.bot_data.get("main_menu"))
    return ConversationHandler.END


async def on_bd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_message("Скасовано.", reply_markup=context.application.bot_data.get("main_menu"))
    return ConversationHandler.END


def build_handler(persistent: bool = False) -> ConversationHandler:
    from telegram.ext import CommandHandler
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(on_bd_start, pattern=r"^bd:set$")],
        states={DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.Regex(T.MENU_REGEX), on_bd_text)]},
        fallbacks=[CommandHandler("cancel", on_bd_cancel), MessageHandler(filters.Regex(T.MENU_REGEX), on_bd_cancel)],
        allow_reentry=True,
        conversation_timeout=None if persistent else 30 * 60,
        name="birthday",
        persistent=persistent,
    )
