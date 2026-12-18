import asyncio
import re
import io
import json
import logging
import os
import sys
import time
from typing import Optional
from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
    ContextTypes,
)
from telegram.constants import ChatAction

from config import (
    TELEGRAM_BOT_TOKEN,
    PROCESSING_MESSAGE,
    ERROR_MESSAGE,
    NO_FACE_MESSAGE,
    ARCADE_WEBAPP_URL,
)
from config import (
    BOOKING_WIDGET_URL,
    CHAT_MENU_BOOKING_TEXT,
    CHAT_MENU_BUTTON,
    REMINDER_INTERVAL,
    SHOP,
    booking_locations,
)
from openai_service import analyze_photo_and_get_hairstyles, generate_all_hairstyle_images
import admin
import admin_notify
import booking
import bonuses
import broadcast
import portfolio
import menu
import reminders
import comeback
import free_windows
import visit_calendar
import reviews
import team
import waitlist
import texts
from altegio import make_client
from linkstore import LinkStore
from voice import make_assistant

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "api"))
import _kv  # noqa: E402

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and Telegram's URLs contain the bot token: keep it out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Bottom menu: Записатися · Мій запис / Підібрати стрижку · Ігри / Послуги й ціни · Контакти.
# "🎮 Ігри" answers with INLINE web_app buttons (menu.games_markup), never a reply-keyboard
# web_app button: only inline / chat-menu launches hand the Mini App the signed initData
# the leaderboard API needs to know who is playing.
MAIN_MENU_KEYBOARD = menu.main_menu_keyboard()


# Where people open the bot from: t.me/custom_true_bot?start=<source> (site button, QR codes).
START_SOURCES = ("site", "qr_desk", "qr_mirror", "instagram", "referral")
FIRST_SOURCE = "bb:src"  # hash: chat id -> the source it first came from


async def track_start_source(chat_id: int, arg: str) -> Optional[str]:
    """Count an open from a known source, and a new person the first time this chat brings one."""
    if (arg or "").startswith("ref_"):  # a friend's personal link (bonuses.py)
        arg = "referral"
    src = arg if arg in START_SOURCES else ("other" if re.fullmatch(r"[a-z0-9_]{2,32}", arg or "") else None)
    if src is None:
        return None
    try:
        first = await asyncio.to_thread(_kv.pipeline, ["HMGET", FIRST_SOURCE, str(chat_id)])
        await admin_notify.count_event("open_" + src)
        if not first[0][0]:
            await asyncio.to_thread(_kv.pipeline, ["HSET", FIRST_SOURCE, str(chat_id), src])
            await admin_notify.count_event("joined_" + src)
    except Exception as e:  # noqa: BLE001 - bookkeeping must not break /start
        logger.warning("start source %s: %s", src, e)
    return src


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /start command (also /start <source> from the site and the QR codes)."""
    args = getattr(context, "args", None) or []
    if args and args[0].startswith("ref_"):  # «приведи друга»: only people new to the bot count
        links = context.application.bot_data.get("links")
        try:
            chat_id = update.effective_chat.id
            known = (await asyncio.to_thread(_kv.pipeline, ["HMGET", FIRST_SOURCE, str(chat_id)]))[0][0]
            is_new = not known and not (links is not None and await links.phone_for_chat(chat_id))
            if links is not None:
                await bonuses.attach(context.bot, links, chat_id, args[0][4:], is_new)
        except Exception:  # noqa: BLE001 — /start must always answer
            logger.exception("referral attach failed")
    if args:
        await track_start_source(update.effective_chat.id, args[0])
    await update.message.reply_text(texts.WELCOME, reply_markup=MAIN_MENU_KEYBOARD)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /help command."""
    await update.message.reply_text(
        texts.HELP,
        reply_markup=MAIN_MENU_KEYBOARD,
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Main handler: receives user photo, runs AI analysis,
    generates 6 hairstyle options, sends them back.
    """
    user = update.effective_user
    logger.info(f"Received photo from user {user.id} (@{user.username})")

    # Send processing message
    processing_msg = await update.message.reply_text(PROCESSING_MESSAGE)

    try:
        # Download the highest-resolution version of the photo
        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id,
            action=ChatAction.UPLOAD_PHOTO,
        )

        # A compressed photo, or a photo sent as a file (document)
        if update.message.photo:
            photo_file = await update.message.photo[-1].get_file()
        else:
            photo_file = await update.message.document.get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        logger.info(f"Downloaded photo ({len(photo_bytes)} bytes) from user {user.id}")

        # Step 1: Analyze photo with GPT-4 Vision
        await processing_msg.edit_text(
            "Крок 1/3: аналізую форму обличчя і тип волосся…"
        )

        analysis = await analyze_photo_and_get_hairstyles(bytes(photo_bytes))

        hairstyles = analysis.get("hairstyles", [])
        if not hairstyles:
            await processing_msg.edit_text(NO_FACE_MESSAGE)
            return

        hair_type = analysis.get("hair_type", "unknown")
        logger.info(
            f"Analysis for user {user.id}: hair={hair_type}, "
            f"styles={len(hairstyles)}"
        )

        # Step 2: Edit original photo with gpt-image-1
        await processing_msg.edit_text(
            "Крок 2/3: генерую 6 стрижок на вашому фото…\n"
            "Це займає 30–60 секунд."
        )

        generated = await generate_all_hairstyle_images(analysis, bytes(photo_bytes))

        if not generated:
            await processing_msg.edit_text(ERROR_MESSAGE)
            return

        # Step 3: Send results
        await processing_msg.edit_text(
            f"Крок 3/3: надсилаю {len(generated)} варіантів…"
        )

        # Build summary caption
        summary_lines = [
            f"Ваші {len(generated)} варіантів стрижки!\n",
            f"Тип волосся: {hair_type}\n",
        ]
        for i, style in enumerate(generated, 1):
            summary_lines.append(f"{i}. {style['name']}")

        await update.message.reply_text("\n".join(summary_lines))

        # Send each hairstyle as a photo; with booking on, each one gets "book this haircut"
        bookable = context.application.bot_data.get("altegio") is not None
        styles = []
        for i, style in enumerate(generated, 1):
            caption = (
                f"Варіант {i}: {style['name']}\n\n"
                f"{style['reason']}"
            )
            # Truncate caption to Telegram's 1024-char limit
            if len(caption) > 1024:
                caption = caption[:1021] + "..."

            sent = await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=io.BytesIO(style["image_bytes"]),
                caption=caption,
                reply_markup=booking.style_button(i - 1) if bookable else None,
            )
            photo = getattr(sent, "photo", None)
            styles.append({"name": style["name"], "file_id": photo[-1].file_id if photo else None})
        context.user_data["styles"] = styles  # booking.start_with_style reads the picked one

        await processing_msg.delete()
        await update.message.reply_text(
            texts.STYLE_DONE if bookable else
            "Готово! Покажіть варіанти майстру й оберіть улюблений ✂️\n"
            "Записатися — кнопка «📅 Записатися» нижче.",
            reply_markup=MAIN_MENU_KEYBOARD,
        )

        logger.info(f"Successfully sent {len(generated)} hairstyles to user {user.id}")

    except Exception as e:
        logger.error(f"Error processing photo for user {user.id}: {e}", exc_info=True)
        await processing_msg.edit_text(ERROR_MESSAGE)


def prepare(app: Application) -> None:
    """Shared services in bot_data (Altegio client, phone links, menu...). Used by polling and webhook."""
    client = make_client()  # None when Altegio tokens are missing (and ALTEGIO_MOCK != 1)
    app.bot_data.update(
        altegio=client,
        links=LinkStore(),
        locations=booking_locations(),
        main_menu=MAIN_MENU_KEYBOARD,
        menu_dispatch=menu.dispatch,
        arcade_url=ARCADE_WEBAPP_URL,
        shop=SHOP,
        voice=make_assistant(),  # None without OPENAI_API_KEY or with VOICE_BOOKING=0
    )


async def post_init(app: Application) -> None:
    """Polling mode: chat menu button, shared services, reminder job."""
    # Default keeps today's "Записатись" -> Altegio booking page; CHAT_MENU_BUTTON=arcade opens the games.
    button = menu.chat_menu_button(CHAT_MENU_BUTTON, ARCADE_WEBAPP_URL, BOOKING_WIDGET_URL, CHAT_MENU_BOOKING_TEXT)
    if button is not None:
        await app.bot.set_chat_menu_button(menu_button=button)
    prepare(app)
    client = app.bot_data["altegio"]
    if client is not None:
        if app.job_queue is None:
            logger.error("No JobQueue: install python-telegram-bot[job-queue]; visit reminders are OFF")
        else:
            app.job_queue.run_repeating(reminders.reminder_job, interval=REMINDER_INTERVAL, first=30,
                                        name="altegio-reminders")


async def post_shutdown(app: Application) -> None:
    client = app.bot_data.get("altegio")
    if client is not None:
        await client.aclose()


async def handle_non_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any other text: point at the menu."""
    if await reviews.take_feedback(update, context):  # the comment right after a low rating
        return
    await update.message.reply_text(texts.FALLBACK, reply_markup=MAIN_MENU_KEYBOARD)


CHATS = "bb:chats"  # every private chat that wrote to the bot: id -> {name, username, last}


async def record_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remember who uses the bot (Telegram gives bots no subscriber list), for future announcements."""
    chat, user = update.effective_chat, update.effective_user
    if chat is None or chat.type != "private" or user is None:
        return
    entry = {"name": user.full_name, "username": user.username or "", "last": int(time.time())}
    try:
        await asyncio.to_thread(_kv.pipeline, ["HSET", CHATS, str(chat.id), json.dumps(entry, ensure_ascii=False)])
    except Exception as e:  # noqa: BLE001 - never block the update because of bookkeeping
        logger.warning("record_chat failed: %s", e)


MENU_SEEN = "bb:menuv"  # chat id -> menu.menu_version() of the bottom menu that chat was last sent
MENU_VERSION = menu.menu_version(MAIN_MENU_KEYBOARD)
SAFE_CALLBACKS = ("rm:", "rv:", "cb:")  # reminder, review and comeback buttons: no flow is waiting for typed input


def _menu_moment(update: Update) -> str:
    """When the client's bottom menu may be swapped: "send" (they tapped a menu button, or a reminder, review
    or comeback button), "mark" (/help, plain /start or /start <source>: their reply carries the menu), else ""."""
    msg = update.message
    if msg is not None:
        text = (msg.text or "").strip()
        if text in ("/start", "/help") or (text.startswith("/start ") and not text.startswith("/start team_")):
            return "mark"
        return "send" if text in menu.MENU_LABELS else ""
    q = update.callback_query
    return "send" if q is not None and (q.data or "").startswith(SAFE_CALLBACKS) else ""


async def refresh_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Silent menu update: a client who still has an older bottom menu gets the current one the next time
    they use it (never mid-booking, never as a broadcast). Telegram has no way to push a keyboard otherwise."""
    chat = update.effective_chat
    if chat is None or chat.type != "private":
        return
    moment = _menu_moment(update)
    if not moment:
        return
    try:
        seen = ((await asyncio.to_thread(_kv.pipeline, ["HMGET", MENU_SEEN, str(chat.id)]))[0] or [None])[0]
        if seen == MENU_VERSION:
            return
        if moment == "send":
            await context.bot.send_message(chat.id, texts.MENU_UPDATED, reply_markup=MAIN_MENU_KEYBOARD)
            context.menu_refreshed = True  # menu.dispatch then skips its own "old games button" refresh
        await asyncio.to_thread(_kv.pipeline, ["HSET", MENU_SEEN, str(chat.id), MENU_VERSION])
    except Exception as e:  # noqa: BLE001 - never block the update because of the menu
        logger.warning("menu refresh failed: %s", e)


def add_handlers(app: Application, persistent: bool = False) -> Application:
    app.add_handler(TypeHandler(Update, record_chat), group=-1)  # runs before, never stops, the handlers below
    app.add_handler(TypeHandler(Update, refresh_menu), group=-2)  # one handler per group runs: own group
    for h in team.handlers():  # /start team_<token> must win over the plain /start below; /me
        app.add_handler(h)
    # Announcements to all bot users (barbers/admins): its text/photo step must win over booking and the
    # AI haircut photo handler while it is open; it matches nothing otherwise.
    app.add_handler(broadcast.build_handler(persistent=persistent))
    for h in broadcast.handlers():
        app.add_handler(h)
    app.add_handler(bonuses.build_handler(persistent=persistent))  # «🎂 Вказати день народження»
    app.add_handler(portfolio.build_handler(persistent=persistent))  # a barber adds a photo of his work
    for h in portfolio.handlers():
        app.add_handler(h)
    # Booking first: its contact/text steps must win over the catch-all text handler below.
    app.add_handler(booking.build_handler(persistent=persistent))
    for h in reminders.handlers():
        app.add_handler(h)
    for h in menu.handlers():  # menu buttons, prices, contact sharing outside booking
        app.add_handler(h)
    for h in admin.handlers():  # /admin panel, only for ADMIN_CHAT_IDS
        app.add_handler(h)
    for h in reviews.handlers() + waitlist.handlers() + comeback.handlers() + visit_calendar.handlers() \
            + free_windows.handlers():
        app.add_handler(h)
    app.add_handler(CallbackQueryHandler(booking.stale_button, pattern=r"^bk:"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_non_photo)
    )
    return app


def build_webhook_application(persistence) -> Application:
    """One Application per webhook call (Vercel): state comes from `persistence`, no JobQueue
    (reminders run from the Vercel cron, api/cron_reminders.py)."""
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).persistence(persistence).job_queue(None).build()
    return add_handlers(app, persistent=True)


def main() -> None:
    """Local / server polling mode. Production runs as a webhook: api/webhook.py."""
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is not set in .env file")

    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    add_handlers(app)
    logger.info("Barber Style Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
