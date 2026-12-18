"""
The bot watches itself: when it cannot work, the admins hear about it at once.

- Altegio refuses the bot's access to bookings (401/403: the OAuth app was disconnected or its secret
  reissued; before the OAuth switch, an expired ALTEGIO_USER_TOKEN) → bookings, reminders and barber
  notifications stop.
- Altegio refuses the partner token (barbers' list fails) → online booking in the bot stops.
- The database (Neon) does not answer → conversations, links and statistics stop.

check() runs at the start of every reminders cron pass (api/cron_reminders.py); report() is also
called when a client's own action fails with such an error. Each problem is announced twice a day while
it lasts — once before 14:00 and once after (owner's choice; a mark in the store, and when the store
itself is down, at 09:xx and 15:xx Kyiv) — and a «✅ знову працює» follows when it is fixed. The 9:00
digest carries a one-line status.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from telegram.error import TelegramError

import admin_notify
from altegio import AltegioError

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "api"))
import _kv  # noqa: E402

logger = logging.getLogger(__name__)
TZ = ZoneInfo("Europe/Kyiv")
MARK = "bb:alert:%s:%s"     # kind, day:half -> "1": announced in this half of the day
SPLIT_HOUR = 14             # the day's two halves: before / after 14:00 Kyiv
FALLBACK_HOURS = (9, 15)    # when the store is down: no marks, so only at these hours
STATE = "bb:alert:open:%s"  # kind -> "1": a problem is open (for the "fixed" message)

TEXTS = {
    "altegio_user": (
        "⚠️ Altegio не приймає ключ доступу бота до записів.\n"
        "Зупинилися: запис через бот, «Мій запис», нагадування, сповіщення майстрам.\n\n"
        "Що перевірити в Altegio → Developer Hub → застосунок бота → API Access: застосунок підключений до філії, "
        "доступи до записів і клієнтів увімкнені, Client Secret не перевипускали (якщо перевипускали — новий треба "
        "записати у Vercel як ALTEGIO_CLIENT_SECRET і перевикласти бота). "
        "Напишіть Claude «Altegio 401» — він підкаже."),
    "altegio_partner": (
        "⚠️ Altegio не приймає партнерський ключ бота (ALTEGIO_PARTNER_TOKEN): онлайн-запис у боті не працює.\n"
        "Що зробити: перевірити Partner Token у Altegio → Developer Hub і оновити його у Vercel."),
    "db": (
        "⚠️ База даних бота (Neon) не відповідає: розмови, нагадування й статистика можуть не працювати.\n"
        "Що зробити: перевірити Neon Console (ліміти тарифу, статус проєкту barber-games-db)."),
}
FIXED = {
    "altegio_user": "✅ Altegio знову працює: записи, нагадування й сповіщення відновилися.",
    "altegio_partner": "✅ Партнерський ключ Altegio знову працює.",
    "db": "✅ База даних бота знову відповідає.",
}


def kind_of(exc: BaseException) -> Optional[str]:
    """Which problem an exception means, if it is one the admins must hear about."""
    if isinstance(exc, AltegioError) and getattr(exc, "status", None) in (401, 403):
        return "altegio_user"
    if isinstance(exc, _kv.RedisError):
        return "db"
    return None


async def _send(bot, text: str) -> int:
    sent = 0
    for chat in admin_notify.notify_chat_ids():
        try:
            await bot.send_message(chat_id=chat, text=text)
            sent += 1
        except TelegramError as e:
            logger.warning("health alert to %s failed: %s", chat, e)
    return sent


async def _kvs(*commands):
    return await asyncio.to_thread(_kv.pipeline, *commands)


async def alert(bot, kind: str, now: Optional[datetime] = None) -> bool:
    """Announce a problem twice a day (once before and once after SPLIT_HOUR). True when a message went out."""
    if bot is None or kind not in TEXTS:
        return False
    now = now or datetime.now(TZ)
    try:
        half = "%s:%s" % (now.date().isoformat(), "am" if now.hour < SPLIT_HOUR else "pm")
        first = (await _kvs(["SET", MARK % (kind, half), "1", "EX", 2 * 86400, "NX"],
                           ["SET", STATE % kind, "1"]))[0]
        if first is None:
            return False
    except Exception:  # noqa: BLE001 — the store is down too: no marks, so only a few times a day
        if not (now.hour in FALLBACK_HOURS and now.minute < 30):
            return False
    return await _send(bot, TEXTS[kind]) > 0


async def resolved(bot, kind: str) -> bool:
    """Send «✅ fixed» if this problem was announced and is open."""
    if bot is None:
        return False
    try:
        was = (await _kvs(["GETDEL", STATE % kind]))[0]
    except Exception:  # noqa: BLE001
        return False
    if not was:
        return False
    return await _send(bot, FIXED[kind]) > 0


async def report(bot, exc: BaseException) -> None:
    """For handlers: a client's action failed — alert if it is a known outage."""
    kind = kind_of(exc)
    if kind:
        try:
            await alert(bot, kind)
        except Exception:  # noqa: BLE001 — never break the client's reply
            logger.exception("health report failed")


async def check(client, locations, bot, now: Optional[datetime] = None) -> dict:
    """Probe the database and both Altegio tokens. {"db", "altegio_user", "altegio_partner"}: ok / error."""
    now = now or datetime.now(TZ)
    out = {}
    try:
        await _kvs(["GET", "bb:health"])
        out["db"] = "ok"
    except Exception as e:  # noqa: BLE001
        logger.warning("health: database: %s", e)
        out["db"] = "error"
    loc = next(iter(locations), None)
    if client is not None and loc is not None:
        try:
            await client.list_staff(loc)                      # partner token only
            out["altegio_partner"] = "ok"
        except AltegioError as e:
            out["altegio_partner"] = "error" if e.status in (401, 403) else "unknown"
        try:                                                  # needs the user token
            await client.list_appointments(loc, now, now + timedelta(minutes=1))
            out["altegio_user"] = "ok"
        except AltegioError as e:
            out["altegio_user"] = "error" if e.status in (401, 403) else "unknown"
    for kind, state in out.items():
        if state == "error":
            await alert(bot, kind, now)
        elif state == "ok" and out.get("db") == "ok":
            await resolved(bot, kind)
    return out


def status_line(state: dict) -> str:
    """For the morning digest."""
    names = {"altegio_user": "Altegio (записи)", "altegio_partner": "Altegio (онлайн-запис)", "db": "база"}
    bad = [names[k] for k, v in state.items() if v == "error"]
    return ("⚠️ Не працює: " + ", ".join(bad)) if bad else "✅ Бот: Altegio і база працюють"
