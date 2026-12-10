"""
Announcements to everyone who uses the bot ("сьогодні не працюємо", "є вільні вікна", акції), with moderation.

- Who writes: barbers linked in the bot's team, and admins. «📢 Оголошення всім» in their /admin panel,
  or /post.
- Flow: send a text, or one photo with a caption → the bot shows the announcement exactly as clients
  will see it and how many people will get it → «Надіслати».
  A barber's announcement goes to moderation first: the notification chat (@Custom_true_barbershop,
  admin_notify.notify_chat_ids) gets it with «✅ Розіслати» / «❌ Відхилити», and only an admin can
  press them; the barber is told either way. An admin's announcement goes out straight away.
- Who receives: every private chat the bot knows (bb:chats, written by bot.record_chat), except chats
  that pressed «🔕 Не надсилати оголошення» (bb:newsoff:<chat>) and the author. Under every
  announcement: «📅 Записатися» and «🔕 Не надсилати оголошення» — so a client who does not want them
  switches them off instead of blocking the bot (and losing visit reminders with it).
- A barber's announcement is signed «— <ім'я>, Custom True».
- Timer: «⏰ Запланувати» — a quick choice (сьогодні 18:00, завтра 09:00…) or a typed «12.12 09:00» /
  «завтра 10:30». The reminders cron (every 30 min, 07:00–20:30 Kyiv) sends it, so times are rounded up to
  :00 / :30 and must fall between 07:00 and 20:30, at most 30 days ahead. A scheduled announcement can be
  cancelled with «🗑 Скасувати розсилку» until it goes out. A barber's scheduled announcement still goes
  through moderation first.
- Sending: ~20 messages a second (Telegram allows ~30), inside the webhook call / cron run, so a few
  thousand recipients at most per announcement.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from typing import Optional, Union
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler,
                          MessageHandler, filters)

import admin_notify
import team
import texts as T
from altegio import AltegioError

logger = logging.getLogger(__name__)

CONTENT, CONFIRM, WHEN = range(3)
POSTS = "bb:bcast:"          # + id -> the announcement waiting for (or after) moderation, 30 days
QUEUE = "bb:bcast:queue"     # hash: id -> unix time to send (scheduled announcements)
TZ = ZoneInfo("Europe/Kyiv")
SEND_FROM, SEND_TO = (7, 0), (20, 30)  # what the 30-minute cron covers in both winter and summer time
MAX_AHEAD = timedelta(days=30)
POST_TTL = 30 * 86400
OPTOUT = "bb:newsoff:"       # + chat id -> "1": no announcements for this chat
CHATS = "bb:chats"
MAX_TEXT = 3500
MAX_CAPTION = 1024           # Telegram's limit for a photo caption, signature included
PAUSE = 0.05                 # between messages: ~20 a second

PROMPT = ("📢 Оголошення всім клієнтам бота\n\nНадішліть текст або одне фото з підписом — наприклад, "
          "«Завтра, 12.12, не працюємо» або фото роботи. Я покажу, як його побачать клієнти, і скільки людей "
          "його отримає, перш ніж надсилати.\n\n/cancel — скасувати")
ONLY_TEAM = "Оголошення можуть надсилати адміністратори й майстри команди Custom True."


def signed(text: str, name: Optional[str]) -> str:
    text = (text or "").strip()
    if not name:
        return text
    sig = "— %s, Custom True" % name
    return (text + "\n\n" + sig) if text else sig


def client_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("📅 Записатися", callback_data="bk:new"),
                                  InlineKeyboardButton("🔕 Не надсилати оголошення", callback_data="bc:off")]])


async def recipients(links, exclude=()) -> list:
    """Chat ids that get an announcement: every known private chat, minus opt-outs and `exclude`."""
    raw = (await links._pipe(["HGETALL", CHATS]))[0] or []
    chats = [int(raw[i]) for i in range(0, len(raw) - 1, 2) if str(raw[i]).lstrip("-").isdigit()]
    chats = [c for c in chats if c > 0 and c not in set(exclude)]  # private chats only
    if not chats:
        return []
    off = await links._pipe(*[["GET", OPTOUT + str(c)] for c in chats])
    return [c for c, o in zip(chats, off) if not o]


async def _author(update: Update, context) -> Optional[dict]:
    """{"admin": bool, "staff": id or None, "name": barber name or None}; None for everyone else."""
    chat_id = update.effective_chat.id
    is_admin = chat_id in admin_notify.admin_chat_ids()
    sid = await team.staff_for_chat(chat_id)
    if not is_admin and sid is None:
        return None
    name = None
    if sid is not None and not is_admin:
        bd = context.application.bot_data
        client, locations = bd.get("altegio"), bd.get("locations") or {}
        if client is not None:
            try:
                name = {s.id: s.name for loc in locations for s in await client.list_staff(loc)}.get(sid)
            except AltegioError:
                name = None
        name = name or admin_notify.user_name(update.effective_user)
    return {"admin": is_admin, "staff": sid, "name": name}


async def _send(bot, chat_id, post: dict, reply_markup=None):
    if post.get("photo"):
        return await bot.send_photo(chat_id=chat_id, photo=post["photo"], caption=post["text"] or None,
                                    reply_markup=reply_markup)
    return await bot.send_message(chat_id=chat_id, text=post["text"], reply_markup=reply_markup,
                                  disable_web_page_preview=True)


async def send_all(bot, links, post: dict, exclude=()) -> dict:
    """Send to every recipient. {"sent", "blocked", "failed", "total"}."""
    to = await recipients(links, exclude)
    out = {"sent": 0, "blocked": 0, "failed": 0, "total": len(to)}
    markup = client_markup()
    for chat_id in to:
        for attempt in range(2):
            try:
                await _send(bot, chat_id, post, reply_markup=markup)
                out["sent"] += 1
                break
            except RetryAfter as e:  # flood control: wait as told, then try once more
                await asyncio.sleep(min(float(getattr(e, "retry_after", 1) or 1), 10))
                if attempt:
                    out["failed"] += 1
            except Forbidden:        # blocked the bot or deleted the account
                out["blocked"] += 1
                break
            except TelegramError as e:
                logger.info("announcement to %s failed: %s", chat_id, e)
                out["failed"] += 1
                break
        await asyncio.sleep(PAUSE)
    await admin_notify.count_event("broadcast_sent", out["sent"])
    return out


def _report(r: dict) -> str:
    extra = []
    if r["blocked"]:
        extra.append("заблокували бота: %d" % r["blocked"])
    if r["failed"]:
        extra.append("не доставлено: %d" % r["failed"])
    return "✅ Розіслано: %d з %d%s" % (r["sent"], r["total"], (" (" + ", ".join(extra) + ")") if extra else "")


# ------------------------------------------------------------------ the timer

def _round_up(dt: datetime) -> datetime:
    dt = dt.replace(second=0, microsecond=0)
    if dt.minute in (0, 30):
        return dt
    return dt.replace(minute=30) if dt.minute < 30 else dt.replace(minute=0) + timedelta(hours=1)


def when_text(dt: datetime) -> str:
    dt = dt.astimezone(TZ)
    return "%s, %s о %s" % (T.WEEKDAYS[dt.weekday()], dt.strftime("%d.%m"), dt.strftime("%H:%M"))


def check_time(dt: datetime, now: datetime) -> Union[datetime, str]:
    """The send time rounded up to :00/:30, or why it cannot be used."""
    dt = _round_up(dt.astimezone(TZ))
    if dt <= now:
        return "Цей час уже минув. Оберіть пізніший."
    if dt - now > MAX_AHEAD:
        return "Можна запланувати не більше ніж на 30 днів наперед."
    if not (SEND_FROM <= (dt.hour, dt.minute) <= SEND_TO):
        return "Оголошення надсилаються з 07:00 до 20:30 — так клієнти не отримають їх уночі."
    return dt


def parse_when(text: str, now: datetime) -> Union[datetime, str]:
    """«12.12 09:00», «12.12.2026 9:30», «завтра 10:00», «сьогодні 18:00», «18:00» (today, or tomorrow if past)."""
    t = (text or "").strip().lower().replace("о ", " ").replace("на ", " ")
    m = re.search(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2})[:.](\d{2})", t)
    try:
        if m:
            d, mo, y, hh, mm = m.groups()
            year = int(y) + (2000 if y and len(y) == 2 else 0) if y else now.year
            dt = datetime(year, int(mo), int(d), int(hh), int(mm), tzinfo=TZ)
            if not y and dt < now - timedelta(days=1):
                dt = dt.replace(year=dt.year + 1)
            return check_time(dt, now)
        m = re.search(r"(\d{1,2})[:.](\d{2})", t)
        if m:
            hh, mm = int(m.group(1)), int(m.group(2))
            day = now.date() + timedelta(days=1 if "завтра" in t else 2 if "післязавтра" in t else 0)
            dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)
            if "сьогодні" not in t and "завтра" not in t and dt <= now:
                dt += timedelta(days=1)
            return check_time(dt, now)
    except ValueError:
        pass
    return "Не зрозумів дату й час. Напишіть, наприклад: «12.12 09:00» або «завтра 10:30»."


def quick_times(now: datetime) -> list:
    out = []
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    for d, h, m in ((today, 12, 0), (today, 18, 0), (tomorrow, 9, 0), (tomorrow, 10, 0), (tomorrow, 18, 0)):
        dt = check_time(datetime(d.year, d.month, d.day, h, m, tzinfo=TZ), now)
        if isinstance(dt, datetime) and dt - now >= timedelta(minutes=30):
            out.append(dt)
    return out[:4]


def _now() -> datetime:
    return datetime.now(TZ)


async def _queue(links, rec: dict) -> None:
    await links._pipe(["SET", POSTS + rec["id"], json.dumps(rec, ensure_ascii=False), "EX", POST_TTL],
                      ["HSET", QUEUE, rec["id"], str(int(rec["send_at"]))])


def _cancel_markup(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Скасувати розсилку", callback_data="bc:uns:" + pid)]])


async def run_due(bot, links, now: Optional[datetime] = None) -> int:
    """Cron: send the scheduled announcements whose time has come. Returns how many went out."""
    now = now or _now()
    raw = (await links._pipe(["HGETALL", QUEUE]))[0] or []
    due = [str(raw[i]) for i in range(0, len(raw) - 1, 2) if float(raw[i + 1]) <= now.timestamp()]
    done = 0
    for pid in due:
        await links._pipe(["HDEL", QUEUE, pid])          # take it first: never twice
        v = (await links._pipe(["GET", POSTS + pid]))[0]
        rec = json.loads(v) if v else None
        if not rec or rec.get("status") != "scheduled":
            continue
        rec["status"] = "sent"
        await links._pipe(["SET", POSTS + pid, json.dumps(rec, ensure_ascii=False), "EX", POST_TTL])
        r = await send_all(bot, links, rec, exclude=[rec["author"]])
        done += 1
        for chat in {rec["author"], *admin_notify.notify_chat_ids()}:
            try:
                await bot.send_message(chat_id=chat, text="⏰ Заплановане оголошення розіслано. " + _report(r))
            except TelegramError as e:
                logger.info("scheduled announcement %s: report to %s failed: %s", pid, chat, e)
    return done


async def on_unschedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """bc:uns:<id> — the author or an admin cancels a scheduled announcement."""
    q = update.callback_query
    pid = q.data.split(":")[2]
    links = context.application.bot_data.get("links")
    v = (await links._pipe(["GET", POSTS + pid]))[0]
    rec = json.loads(v) if v else None
    chat = update.effective_chat.id
    if not rec or (chat != rec.get("author") and chat not in admin_notify.admin_chat_ids()):
        await q.answer()
        return
    if rec.get("status") not in ("scheduled", "pending"):
        await q.answer("Вже %s" % ("розіслано" if rec.get("status") == "sent" else "скасовано"), show_alert=True)
        await _close_buttons(q)
        return
    rec["status"] = "cancelled"
    await links._pipe(["SET", POSTS + pid, json.dumps(rec, ensure_ascii=False), "EX", POST_TTL], ["HDEL", QUEUE, pid])
    await q.answer("Розсилку скасовано")
    try:
        await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Скасовано", callback_data="bc:done")]]))
    except BadRequest:
        pass


# ------------------------------------------------------------------ the author's conversation

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query is not None:
        await update.callback_query.answer()
    chat = update.effective_chat
    who = await _author(update, context)
    if who is None:
        await chat.send_message(ONLY_TEAM)
        return ConversationHandler.END
    context.user_data["bc"] = {"who": who, "ts": time.time()}
    await chat.send_message(PROMPT)
    return CONTENT


async def on_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = context.user_data.get("bc")
    msg = update.message
    if not st or msg is None:
        return ConversationHandler.END
    who = st["who"]
    photo = msg.photo[-1].file_id if getattr(msg, "photo", None) else None
    raw = (msg.caption if photo else msg.text) or ""
    if not raw.strip() and not photo:
        await msg.reply_text("Надішліть текст або фото з підписом.")
        return CONTENT
    text = signed(raw, who.get("name"))
    if photo and len(text) > MAX_CAPTION:
        await msg.reply_text("Підпис до фото задовгий (%d з %d символів). Скоротіть, будь ласка." % (len(text), MAX_CAPTION))
        return CONTENT
    if not photo and len(raw) > MAX_TEXT:
        await msg.reply_text("Текст задовгий (%d символів, максимум %d). Скоротіть, будь ласка." % (len(raw), MAX_TEXT))
        return CONTENT
    st["post"] = {"text": text, "photo": photo}
    links = context.application.bot_data.get("links")
    n = len(await recipients(links, exclude=[update.effective_chat.id])) if links is not None else 0
    send_label = "✅ Розіслати зараз %d людям" % n if who["admin"] else "📨 Зараз — адміну на перевірку"
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton(send_label, callback_data="bc:send")],
        [InlineKeyboardButton("⏰ Запланувати на час", callback_data="bc:when")],
        [InlineKeyboardButton("✏️ Інший текст", callback_data="bc:redo"),
         InlineKeyboardButton("✖️ Скасувати", callback_data="bc:x")],
    ])
    await update.effective_chat.send_message(
        "Так його побачать клієнти 👇 (під ним будуть кнопки «📅 Записатися» і «🔕 Не надсилати оголошення»). "
        "Отримають: %d %s." % (n, _people(n)))
    await _send(context.bot, update.effective_chat.id, st["post"], reply_markup=buttons)
    return CONFIRM


def _people(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "людина"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "людини"
    return "людей"


async def _close_buttons(q):
    try:
        await q.edit_message_reply_markup(None)
    except BadRequest:
        pass


async def on_send(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _close_buttons(q)
    return await _finish(update, context, None)


async def on_when(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """bc:when — pick when to send."""
    q = update.callback_query
    await q.answer()
    await _close_buttons(q)
    if not (context.user_data.get("bc") or {}).get("post"):
        await update.effective_chat.send_message(T.SESSION_EXPIRED)
        return ConversationHandler.END
    rows = [[InlineKeyboardButton(when_text(dt), callback_data="bc:at:%d" % int(dt.timestamp()))] for dt in quick_times(_now())]
    rows.append([InlineKeyboardButton("✖️ Скасувати", callback_data="bc:x")])
    await update.effective_chat.send_message(
        "⏰ Коли надіслати? Оберіть або напишіть дату й час, наприклад «12.12 09:00» чи «завтра 10:30».\n"
        "Час — з 07:00 до 20:30, крок 30 хвилин.", reply_markup=InlineKeyboardMarkup(rows))
    return WHEN


async def on_at(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _close_buttons(q)
    dt = check_time(datetime.fromtimestamp(int(q.data.split(":")[2]), TZ), _now())
    if isinstance(dt, str):
        await update.effective_chat.send_message(dt + " Напишіть інший час.")
        return WHEN
    return await _finish(update, context, dt)


async def on_when_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dt = parse_when(update.message.text, _now())
    if isinstance(dt, str):
        await update.message.reply_text(dt)
        return WHEN
    return await _finish(update, context, dt)


async def _finish(update: Update, context, send_at: Optional[datetime]):
    """Send now, schedule, or (a barber's) send to moderation — with the time if one was picked."""
    st = context.user_data.pop("bc", None)
    chat = update.effective_chat
    if not st or not st.get("post"):
        await chat.send_message(T.SESSION_EXPIRED)
        return ConversationHandler.END
    who, post = st["who"], st["post"]
    links = context.application.bot_data.get("links")
    pid = secrets.token_hex(4)
    rec = dict(post, id=pid, author=chat.id, staff=who.get("staff"), name=who.get("name") or "",
               at=int(time.time()), send_at=int(send_at.timestamp()) if send_at else None)
    if who["admin"]:
        if send_at is None:
            await chat.send_message("⏳ Розсилаю…")
            r = await send_all(context.bot, links, post, exclude=[chat.id])
            await chat.send_message(_report(r))
            return ConversationHandler.END
        rec["status"] = "scheduled"
        await _queue(links, rec)
        n = len(await recipients(links, exclude=[chat.id]))
        await chat.send_message("⏰ Заплановано на %s. Отримають приблизно %d %s." % (when_text(send_at), n, _people(n)),
                                reply_markup=_cancel_markup(pid))
        return ConversationHandler.END
    rec["status"] = "pending"
    await links._pipe(["SET", POSTS + pid, json.dumps(rec, ensure_ascii=False), "EX", POST_TTL])
    n = len(await recipients(links, exclude=[chat.id]))
    ok_label = ("✅ Запланувати (%d людям)" % n) if send_at else ("✅ Розіслати %d людям" % n)
    mod = InlineKeyboardMarkup([[InlineKeyboardButton(ok_label, callback_data="bc:ok:" + pid),
                                 InlineKeyboardButton("❌ Відхилити", callback_data="bc:no:" + pid)]])
    sent = 0
    head = "📢 %s пропонує оголошення всім клієнтам бота%s:" % (
        rec["name"] or "Майстер", (" на " + when_text(send_at)) if send_at else "")
    for admin_chat in admin_notify.notify_chat_ids():
        try:
            await context.bot.send_message(chat_id=admin_chat, text=head)
            await _send(context.bot, admin_chat, post, reply_markup=mod)
            sent += 1
        except TelegramError as e:
            logger.warning("announcement moderation to %s failed: %s", admin_chat, e)
    await admin_notify.count_event("broadcast_proposed")
    await chat.send_message(("📨 Надіслано адміну на перевірку%s. Повідомлю, щойно його схвалять."
                             % ((" (розсилка " + when_text(send_at) + ")") if send_at else "")) if sent else
                            "Не вдалося надіслати на перевірку. Спробуйте пізніше або напишіть адміну.",
                            reply_markup=_cancel_markup(pid) if sent else None)
    return ConversationHandler.END


async def on_redo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _close_buttons(q)
    if not context.user_data.get("bc"):
        await update.effective_chat.send_message(T.SESSION_EXPIRED)
        return ConversationHandler.END
    context.user_data["bc"].pop("post", None)
    await update.effective_chat.send_message("Надішліть новий текст або фото з підписом.")
    return CONTENT


async def on_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("bc", None)
    if update.callback_query is not None:
        await update.callback_query.answer()
        await _close_buttons(update.callback_query)
    await update.effective_chat.send_message("Оголошення скасовано.",
                                             reply_markup=context.application.bot_data.get("main_menu"))
    return ConversationHandler.END


# ------------------------------------------------------------------ moderation and opt-out

async def on_moderate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """bc:ok:<id> / bc:no:<id> — only admins decide."""
    q = update.callback_query
    if update.effective_chat.id not in admin_notify.admin_chat_ids():
        await q.answer("Лише адміністратор може це зробити", show_alert=True)
        return
    _, action, pid = q.data.split(":")
    links = context.application.bot_data.get("links")
    raw = (await links._pipe(["GET", POSTS + pid]))[0]
    rec = json.loads(raw) if raw else None
    if not rec:
        await q.answer("Оголошення не знайдено (минуло понад 30 днів)", show_alert=True)
        await _close_buttons(q)
        return
    if rec.get("status") != "pending":
        await q.answer("Це оголошення вже %s" % {"sent": "розіслано", "scheduled": "заплановано",
                                                   "cancelled": "скасовано"}.get(rec["status"], "відхилено"), show_alert=True)
        await _close_buttons(q)
        return
    decider = admin_notify.user_name(update.effective_user)
    later = action == "ok" and rec.get("send_at") and rec["send_at"] > time.time() + 60
    if later:  # approved for later: the cron sends it at its time
        rec.update(status="scheduled", by=decider)
        await _queue(links, rec)
        when = when_text(datetime.fromtimestamp(rec["send_at"], TZ))
        await q.answer("Заплановано")
        try:
            await q.edit_message_reply_markup(InlineKeyboardMarkup([
                [InlineKeyboardButton("⏰ Заплановано на %s · %s" % (when, decider), callback_data="bc:done")],
                [InlineKeyboardButton("🗑 Скасувати розсилку", callback_data="bc:uns:" + pid)]]))
        except BadRequest:
            pass
        try:
            await context.bot.send_message(chat_id=rec["author"], text="✅ Ваше оголошення схвалено й заплановано на %s." % when)
        except TelegramError as e:
            logger.info("announcement %s: author %s not told: %s", pid, rec.get("author"), e)
        return
    # mark first, so a second press (or a second admin) cannot send it twice
    rec.update(status="sent" if action == "ok" else "rejected", by=decider)
    await links._pipe(["SET", POSTS + pid, json.dumps(rec, ensure_ascii=False), "EX", POST_TTL])
    await q.answer("⏳ Розсилаю…" if action == "ok" else "Відхилено")
    if action == "ok":
        r = await send_all(context.bot, links, rec, exclude=[rec["author"]])
        note, to_author = "%s · %s" % (_report(r), decider), "✅ Ваше оголошення розіслано: отримали %d %s." % (r["sent"], _people(r["sent"]))
    else:
        note, to_author = "❌ Відхилено (%s)" % decider, "❌ Адміністратор не розіслав ваше оголошення."
    try:
        await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(note, callback_data="bc:done")]]))
    except BadRequest:
        pass
    try:
        await context.bot.send_message(chat_id=rec["author"], text=to_author)
    except TelegramError as e:
        logger.info("announcement %s: author %s not told: %s", pid, rec.get("author"), e)


async def on_optout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    links = context.application.bot_data.get("links")
    if links is not None:
        await links._pipe(["SET", OPTOUT + str(update.effective_chat.id), "1"])
    await q.answer("Готово: оголошень більше не буде. Нагадування про ваші візити приходитимуть як і раніше.",
                   show_alert=True)
    try:
        await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton("📅 Записатися", callback_data="bk:new")]]))
    except BadRequest:
        pass


async def on_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


def build_handler(persistent: bool = False) -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("post", start), CallbackQueryHandler(start, pattern=r"^bc:new$")],
        states={
            CONTENT: [MessageHandler((filters.PHOTO | (filters.TEXT & ~filters.COMMAND & ~filters.Regex(T.MENU_REGEX))),
                                     on_content)],
            CONFIRM: [CallbackQueryHandler(on_send, pattern=r"^bc:send$"),
                      CallbackQueryHandler(on_when, pattern=r"^bc:when$"),
                      CallbackQueryHandler(on_redo, pattern=r"^bc:redo$")],
            WHEN: [CallbackQueryHandler(on_at, pattern=r"^bc:at:\d+$"),
                   MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.Regex(T.MENU_REGEX), on_when_text)],
        },
        fallbacks=[CommandHandler("cancel", on_cancel), CallbackQueryHandler(on_cancel, pattern=r"^bc:x$"),
                   MessageHandler(filters.Regex(T.MENU_REGEX), on_cancel)],
        allow_reentry=True,
        conversation_timeout=None if persistent else 30 * 60,
        name="broadcast",
        persistent=persistent,
    )


def handlers():
    return [CallbackQueryHandler(on_moderate, pattern=r"^bc:(ok|no):[0-9a-f]+$"),
            CallbackQueryHandler(on_optout, pattern=r"^bc:off$"),
            CallbackQueryHandler(on_unschedule, pattern=r"^bc:uns:[0-9a-f]+$"),
            CallbackQueryHandler(on_done, pattern=r"^bc:done$")]
