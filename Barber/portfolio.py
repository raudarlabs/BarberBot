"""
Barbers' works in the bot: «🖼 Роботи майстра».

- A barber linked in the team presses «📸 Додати роботу» in his /admin panel (or /work) and sends a
  photo (an optional short caption). It goes to moderation: the shop's admin account
  (admin_notify.notify_chat_ids) gets it with «✅ Додати» / «❌ Відхилити»; only an admin decides, and
  the barber is told.
- Approved works are kept per barber (bb:works:<staff>, newest first, at most MAX_WORKS).
- Clients see «🖼 Роботи <ім'я>» next to the barber when booking (the service step) and on his
  prices screen: an album of his latest works and a «📅 Записатися до <ім'я>» button. An admin looking at
  the album also gets «🗑» buttons to remove a work.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler,
                          MessageHandler, filters)

import admin_notify
import team
import texts as T
from altegio import AltegioError

logger = logging.getLogger(__name__)

PHOTO = 0
WORKS = "bb:works:"        # + staff id -> JSON list [{"photo", "caption", "at"}], newest first
PENDING = "bb:workp:"      # + id -> a work waiting for moderation, 30 days
MAX_WORKS = 12
ALBUM = 10                 # Telegram's limit for one album
MAX_CAPTION = 200


async def works(links, staff_id: int) -> List[dict]:
    raw = (await links._pipe(["GET", WORKS + str(staff_id)]))[0]
    try:
        return json.loads(raw) if raw else []
    except ValueError:
        return []


async def _save(links, staff_id: int, items: List[dict]) -> None:
    await links._pipe(["SET", WORKS + str(staff_id), json.dumps(items[:MAX_WORKS], ensure_ascii=False)])


def works_button(loc: int, staff_id: int, name: str) -> InlineKeyboardButton:
    return InlineKeyboardButton("🖼 Роботи %s" % (name.split()[0] if name else "майстра"),
                                callback_data="wk:%d:%d" % (loc, staff_id))


async def button_row(links, loc: int, staff_id: int, name: str) -> list:
    """[[button]] when the barber has works, else []: for the booking and prices screens."""
    try:
        return [[works_button(loc, staff_id, name)]] if links is not None and await works(links, staff_id) else []
    except Exception:  # noqa: BLE001 — a store hiccup must not break booking
        return []


async def _staff_name(context, staff_id: int, fallback: str = "") -> str:
    bd = context.application.bot_data
    client, locations = bd.get("altegio"), bd.get("locations") or {}
    if client is not None:
        try:
            return {s.id: s.name for loc in locations for s in await client.list_staff(loc)}.get(staff_id) or fallback
        except AltegioError:
            pass
    return fallback


# ------------------------------------------------------------------ the barber adds a work

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query is not None:
        await update.callback_query.answer()
    chat = update.effective_chat
    sid = await team.staff_for_chat(chat.id)
    if sid is None:
        await chat.send_message("Роботи додають майстри зі своєї панелі (/admin → «📸 Додати роботу»).")
        return ConversationHandler.END
    context.user_data["pf"] = {"staff": sid, "ts": time.time()}
    await chat.send_message("📸 Надішліть одне фото роботи. Можна з коротким підписом (до %d символів), "
                            "наприклад «фейд + борода».\n\n/cancel — скасувати" % MAX_CAPTION)
    return PHOTO


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = context.user_data.pop("pf", None)
    msg = update.message
    if not st or msg is None or not getattr(msg, "photo", None):
        return ConversationHandler.END
    caption = (msg.caption or "").strip()[:MAX_CAPTION]
    sid = st["staff"]
    name = await _staff_name(context, sid, admin_notify.user_name(update.effective_user))
    pid = secrets.token_hex(4)
    rec = {"id": pid, "staff": sid, "name": name, "photo": msg.photo[-1].file_id, "caption": caption,
           "author": update.effective_chat.id, "at": int(time.time()), "status": "pending"}
    links = context.application.bot_data.get("links")
    await links._pipe(["SET", PENDING + pid, json.dumps(rec, ensure_ascii=False), "EX", 30 * 86400])
    mod = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Додати в роботи", callback_data="pf:ok:" + pid),
                                 InlineKeyboardButton("❌ Відхилити", callback_data="pf:no:" + pid)]])
    sent = 0
    for chat in admin_notify.notify_chat_ids():
        try:
            await context.bot.send_photo(chat_id=chat, photo=rec["photo"], reply_markup=mod,
                                         caption="🖼 %s додає роботу%s" % (name, (": «%s»" % caption) if caption else ""))
            sent += 1
        except TelegramError as e:
            logger.warning("work moderation to %s failed: %s", chat, e)
    await update.effective_chat.send_message("📨 Надіслано адміну на перевірку. Після схвалення фото з'явиться у ваших роботах."
                                             if sent else "Не вдалося надіслати на перевірку. Спробуйте пізніше.")
    return ConversationHandler.END


async def on_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pf", None)
    await update.effective_chat.send_message("Скасовано.", reply_markup=context.application.bot_data.get("main_menu"))
    return ConversationHandler.END


async def on_moderate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """pf:ok:<id> / pf:no:<id> — admins only."""
    q = update.callback_query
    if update.effective_chat.id not in admin_notify.admin_chat_ids():
        await q.answer("Лише адміністратор може це зробити", show_alert=True)
        return
    _, action, pid = q.data.split(":")
    links = context.application.bot_data.get("links")
    raw = (await links._pipe(["GETDEL", PENDING + pid]))[0]   # taken once: a second press does nothing
    rec = json.loads(raw) if raw else None
    if not rec:
        await q.answer("Вже оброблено", show_alert=True)
        return
    decider = admin_notify.user_name(update.effective_user)
    if action == "ok":
        items = await works(links, rec["staff"])
        items.insert(0, {"photo": rec["photo"], "caption": rec.get("caption", ""), "at": rec["at"]})
        await _save(links, rec["staff"], items)
        note, to_author = "✅ Додано (%s)" % decider, "✅ Вашу роботу додано — клієнти бачать її в «🖼 Роботи» під час запису."
    else:
        note, to_author = "❌ Відхилено (%s)" % decider, "❌ Адміністратор не додав цю роботу."
    await q.answer(note)
    try:
        await q.edit_message_reply_markup(InlineKeyboardMarkup([[InlineKeyboardButton(note, callback_data="pf:done")]]))
    except BadRequest:
        pass
    try:
        await context.bot.send_message(chat_id=rec["author"], text=to_author)
    except TelegramError as e:
        logger.info("work %s: author not told: %s", pid, e)


# ------------------------------------------------------------------ clients look

async def on_show(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """wk:<loc>:<staff> — the barber's latest works as an album, then a booking button."""
    q = update.callback_query
    _, loc, sid = q.data.split(":")
    loc, sid = int(loc), int(sid)
    links = context.application.bot_data.get("links")
    items = await works(links, sid) if links is not None else []
    if not items:
        await q.answer("У цього майстра поки немає фото робіт", show_alert=True)
        return
    await q.answer()
    name = await _staff_name(context, sid)
    first = (name.split()[0] if name else "майстра")
    chat = update.effective_chat
    album = [InputMediaPhoto(media=w["photo"], caption=w.get("caption") or None) for w in items[:ALBUM]]
    try:
        if len(album) == 1:
            await context.bot.send_photo(chat_id=chat.id, photo=album[0].media, caption=album[0].caption)
        else:
            await context.bot.send_media_group(chat_id=chat.id, media=album)
    except TelegramError as e:
        logger.warning("works of %s: %s", sid, e)
    rows = [[InlineKeyboardButton("📅 Записатися до %s" % first, callback_data="bk:go:%d:%d" % (loc, sid))]]
    if chat.id in admin_notify.admin_chat_ids():
        rows.append([InlineKeyboardButton("🗑 №%d" % (i + 1), callback_data="pf:del:%d:%d" % (sid, i))
                     for i in range(min(len(items), ALBUM))][:5])
        if len(items) > 5:
            rows.append([InlineKeyboardButton("🗑 №%d" % (i + 1), callback_data="pf:del:%d:%d" % (sid, i))
                         for i in range(5, min(len(items), ALBUM))])
    await chat.send_message("🖼 Роботи %s — %d фото" % (name or "майстра", min(len(items), ALBUM)),
                            reply_markup=InlineKeyboardMarkup(rows))


async def on_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """pf:del:<staff>:<index> — admins remove a work (numbered as in the album)."""
    q = update.callback_query
    if update.effective_chat.id not in admin_notify.admin_chat_ids():
        await q.answer()
        return
    _, _, sid, idx = q.data.split(":")
    links = context.application.bot_data.get("links")
    items = await works(links, int(sid))
    i = int(idx)
    if i >= len(items):
        await q.answer("Цієї роботи вже немає", show_alert=True)
        return
    items.pop(i)
    await _save(links, int(sid), items)
    await q.answer("Видалено. Номери оновляться при наступному перегляді.", show_alert=True)
    try:
        await q.edit_message_reply_markup(None)
    except BadRequest:
        pass


async def on_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


def build_handler(persistent: bool = False) -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("work", start), CallbackQueryHandler(start, pattern=r"^pf:new$")],
        states={PHOTO: [MessageHandler(filters.PHOTO, on_photo)]},
        fallbacks=[CommandHandler("cancel", on_cancel), MessageHandler(filters.Regex(T.MENU_REGEX), on_cancel)],
        allow_reentry=True,
        conversation_timeout=None if persistent else 30 * 60,
        name="portfolio",
        persistent=persistent,
    )


def handlers():
    return [CallbackQueryHandler(on_moderate, pattern=r"^pf:(ok|no):[0-9a-f]+$"),
            CallbackQueryHandler(on_show, pattern=r"^wk:\d+:\d+$"),
            CallbackQueryHandler(on_delete, pattern=r"^pf:del:\d+:\d+$"),
            CallbackQueryHandler(on_done, pattern=r"^pf:done$")]
