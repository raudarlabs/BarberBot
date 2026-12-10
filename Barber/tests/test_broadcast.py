"""Announcements to all bot users (broadcast.py): who may write, preview, moderation, opt-out."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "api"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["ARCADE_DEV"] = "1"
for k in ("DATABASE_URL", "POSTGRES_URL", "ARCADE_DATABASE_URL", "UPSTASH_REDIS_REST_URL", "KV_REST_API_URL"):
    os.environ.pop(k, None)

import json  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

import _kv  # noqa: E402
import broadcast  # noqa: E402
from altegio_fixture import fixture_client  # noqa: E402
from fakes import FakeChat, FakeContext, FakeQuery, FakeUpdate, buttons  # noqa: E402
from linkstore import LinkStore  # noqa: E402
from telegram.error import Forbidden  # noqa: E402
from telegram.ext import ConversationHandler  # noqa: E402

LOC, IGOR = 297851, 875690
LOCATIONS = {LOC: "вул. Володимира Великого, 75"}
ADMIN, BARBER = 1051263236, 777
CLIENTS = [501, 502, 503]


class Bot:
    def __init__(self, blocked=()):
        self.out, self.blocked = [], set(blocked)

    async def _go(self, chat_id, kind, text, markup):
        if chat_id in self.blocked:
            raise Forbidden("bot was blocked by the user")
        self.out.append((chat_id, kind, text, markup))
        return SimpleNamespace(message_id=len(self.out))

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        return await self._go(chat_id, "text", text, reply_markup)

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None, **kw):
        return await self._go(chat_id, "photo:" + photo, caption, reply_markup)


def message(chat, text=None, photo=None, caption=None):
    replies = []

    async def reply_text(t, **kw):
        replies.append(t)
    return SimpleNamespace(chat=chat, text=text, caption=caption,
                           photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id=photo)] if photo else None,
                           reply_text=reply_text, replies=replies)


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _kv._memory = None
        self.client = fixture_client()
        self.links = LinkStore(memory=True)
        self.env = mock.patch.dict(os.environ, {"ADMIN_CHAT_IDS": str(ADMIN), "NOTIFY_CHAT_IDS": "admins"})
        self.env.start()
        await self.links._pipe(["HSET", "bb:team", str(IGOR), json.dumps({"chat": BARBER, "name": "Ігор"})],
                               ["HSET", "bb:team_chat", str(BARBER), str(IGOR)])
        for c in CLIENTS + [ADMIN, BARBER, -100500]:  # a group id is never a recipient
            await self.links._pipe(["HSET", "bb:chats", str(c), json.dumps({"name": "x", "last": 1})])
        self.bot = Bot(blocked=[503])
        self.ctx = FakeContext({"altegio": self.client, "links": self.links, "locations": LOCATIONS, "main_menu": "MENU"})
        self.ctx.bot = self.bot
        # team.staff_for_chat reads the shared store: point it at this test's memory store
        self.patch = mock.patch("team._kvs", self.links._pipe)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        self.env.stop()
        await self.client.aclose()

    def update(self, chat_id, msg=None, data=None):
        chat = FakeChat(chat_id)
        return FakeUpdate(chat, chat_id, query=FakeQuery(data) if data else None, message=msg), chat

    async def test_clients_cannot_post(self):
        upd, chat = self.update(501)
        self.assertEqual(await broadcast.start(upd, self.ctx), ConversationHandler.END)
        self.assertIn("адміністратори й майстри", chat.sent[-1][0])

    async def test_barber_post_goes_to_moderation_then_to_everyone(self):
        upd, chat = self.update(BARBER)
        self.assertEqual(await broadcast.start(upd, self.ctx), broadcast.CONTENT)
        upd, chat = self.update(BARBER, msg=message(FakeChat(BARBER), photo="F1", caption="Завтра не працюю"))
        self.assertEqual(await broadcast.on_content(upd, self.ctx), broadcast.CONFIRM)
        self.assertIn("Отримають: 4 людини", chat.sent[-1][0])        # 3 clients + the admin, not the author
        preview = self.bot.out[-1]
        self.assertEqual(preview[1], "photo:F1")
        self.assertTrue(preview[2].startswith("Завтра не працюю\n\n— Ігор Халай, Custom True"))
        self.assertIn(("📨 Зараз — адміну на перевірку", "bc:send"), buttons(preview[3]))
        self.assertIn(("⏰ Запланувати на час", "bc:when"), buttons(preview[3]))

        self.bot.out.clear()
        upd, chat = self.update(BARBER, data="bc:send")
        await broadcast.on_send(upd, self.ctx)
        self.assertIn("Надіслано адміну на перевірку", chat.sent[-1][0])
        self.assertEqual([o[0] for o in self.bot.out], [ADMIN, ADMIN])  # the note, then the post with buttons
        ok = [d for _, d in buttons(self.bot.out[-1][3]) if d.startswith("bc:ok:")][0]
        self.assertFalse(any(o[0] in CLIENTS for o in self.bot.out))    # nothing reached clients yet

        # a barber cannot approve
        upd, _ = self.update(BARBER, data=ok)
        await broadcast.on_moderate(upd, self.ctx)
        self.assertIn("Лише адміністратор", upd.callback_query.answers[-1])

        self.bot.out.clear()
        upd, _ = self.update(ADMIN, data=ok)
        await broadcast.on_moderate(upd, self.ctx)
        got = [o[0] for o in self.bot.out if o[1] == "photo:F1"]
        self.assertEqual(sorted(got), [501, 502, ADMIN])                 # 503 blocked the bot, author skipped
        self.assertEqual([d for _, d in buttons(self.bot.out[0][3])], ["bk:new", "bc:off"])
        self.assertIn("Розіслано: 3 з 4", upd.callback_query.edits[-1][1].inline_keyboard[0][0].text)
        self.assertIn("заблокували бота: 1", upd.callback_query.edits[-1][1].inline_keyboard[0][0].text)
        self.assertEqual(self.bot.out[-1][0], BARBER)                    # the author is told
        self.assertIn("розіслано", self.bot.out[-1][2])

        self.bot.out.clear()                                             # a second press sends nothing
        upd, _ = self.update(ADMIN, data=ok)
        await broadcast.on_moderate(upd, self.ctx)
        self.assertEqual(self.bot.out, [])
        self.assertIn("вже розіслано", upd.callback_query.answers[-1])

    async def test_admin_posts_straight_away_and_opt_out_works(self):
        upd, _ = self.update(502, data="bc:off")
        await broadcast.on_optout(upd, self.ctx)
        self.assertIn("оголошень більше не буде", upd.callback_query.answers[-1])
        upd, _ = self.update(ADMIN)
        await broadcast.start(upd, self.ctx)
        upd, chat = self.update(ADMIN, msg=message(FakeChat(ADMIN), text="12.12 не працюємо"))
        await broadcast.on_content(upd, self.ctx)
        self.assertEqual(self.bot.out[-1][2], "12.12 не працюємо")       # an admin's post is not signed
        self.assertIn(("✅ Розіслати зараз 3 людям", "bc:send"), buttons(self.bot.out[-1][3]))
        self.bot.out.clear()
        upd, chat = self.update(ADMIN, data="bc:send")
        await broadcast.on_send(upd, self.ctx)
        self.assertEqual(sorted(o[0] for o in self.bot.out), [501, BARBER])  # 502 opted out, 503 blocked
        self.assertIn("Розіслано: 2 з 3", chat.sent[-1][0])

    async def test_rejected_post_is_not_sent(self):
        upd, _ = self.update(BARBER)
        await broadcast.start(upd, self.ctx)
        upd, _ = self.update(BARBER, msg=message(FakeChat(BARBER), text="Акція!"))
        await broadcast.on_content(upd, self.ctx)
        upd, _ = self.update(BARBER, data="bc:send")
        await broadcast.on_send(upd, self.ctx)
        no = [d for _, d in buttons(self.bot.out[-1][3]) if d.startswith("bc:no:")][0]
        self.bot.out.clear()
        upd, _ = self.update(ADMIN, data=no)
        await broadcast.on_moderate(upd, self.ctx)
        self.assertEqual([o[0] for o in self.bot.out], [BARBER])
        self.assertIn("не розіслав", self.bot.out[0][2])

    async def test_caption_limit(self):
        upd, _ = self.update(BARBER)
        await broadcast.start(upd, self.ctx)
        msg = message(FakeChat(BARBER), photo="F2", caption="х" * 1020)
        upd, _ = self.update(BARBER, msg=msg)
        self.assertEqual(await broadcast.on_content(upd, self.ctx), broadcast.CONTENT)
        self.assertIn("задовгий", msg.replies[-1])


class WhenTests(unittest.TestCase):
    NOW = datetime(2030, 1, 7, 9, 10, tzinfo=broadcast.TZ)  # Monday 09:10

    def test_parse(self):
        p = lambda t: broadcast.parse_when(t, self.NOW)  # noqa: E731
        self.assertEqual(p("12.01 09:00"), datetime(2030, 1, 12, 9, 0, tzinfo=broadcast.TZ))
        self.assertEqual(p("завтра 10:30"), datetime(2030, 1, 8, 10, 30, tzinfo=broadcast.TZ))
        self.assertEqual(p("сьогодні 18:00"), datetime(2030, 1, 7, 18, 0, tzinfo=broadcast.TZ))
        self.assertEqual(p("18.00"), datetime(2030, 1, 7, 18, 0, tzinfo=broadcast.TZ))
        self.assertEqual(p("9:05"), datetime(2030, 1, 8, 9, 30, tzinfo=broadcast.TZ))      # past today → tomorrow, rounded up
        self.assertEqual(p("15.01.2030 о 12:10"), datetime(2030, 1, 15, 12, 30, tzinfo=broadcast.TZ))
        self.assertIn("07:00 до 20:30", p("завтра 23:00"))                                     # no night messages
        self.assertIn("07:00 до 20:30", p("завтра 06:30"))
        self.assertIn("30 днів", p("20.03 10:00"))
        self.assertIn("Не зрозумів", p("колись"))
        self.assertIn("минув", broadcast.check_time(self.NOW - timedelta(hours=1), self.NOW))

    def test_quick_times(self):
        q = broadcast.quick_times(self.NOW)
        self.assertEqual(q[0], datetime(2030, 1, 7, 12, 0, tzinfo=broadcast.TZ))
        self.assertTrue(all(dt > self.NOW for dt in q) and len(q) == 4)


class ScheduleTests(BroadcastTests.__bases__[0]):
    NOW = datetime(2030, 1, 7, 9, 10, tzinfo=broadcast.TZ)
    setup = BroadcastTests.asyncSetUp
    teardown = BroadcastTests.asyncTearDown
    update = BroadcastTests.update

    async def asyncSetUp(self):
        await self.setup()
        self.clock = mock.patch("broadcast._now", lambda: self.NOW)
        self.clock.start()

    async def asyncTearDown(self):
        self.clock.stop()
        await self.teardown()

    async def draft(self, chat, text):
        upd, _ = self.update(chat)
        await broadcast.start(upd, self.ctx)
        upd, _ = self.update(chat, msg=message(FakeChat(chat), text=text))
        await broadcast.on_content(upd, self.ctx)
        upd, c = self.update(chat, data="bc:when")
        self.assertEqual(await broadcast.on_when(upd, self.ctx), broadcast.WHEN)
        return c

    async def test_admin_schedules_and_the_cron_sends_on_time(self):
        c = await self.draft(ADMIN, "Завтра працюємо до 18:00")
        self.assertIn("Коли надіслати", c.sent[-1][0])
        self.assertTrue(any(d.startswith("bc:at:") for _, d in buttons(c.sent[-1][1])))
        msg = message(FakeChat(ADMIN), text="завтра 23:00")
        upd, _ = self.update(ADMIN, msg=msg)
        self.assertEqual(await broadcast.on_when_text(upd, self.ctx), broadcast.WHEN)   # night: refused
        self.assertIn("07:00 до 20:30", msg.replies[-1])
        self.bot.out.clear()
        upd, c = self.update(ADMIN, msg=message(FakeChat(ADMIN), text="завтра 10:00"))
        self.assertEqual(await broadcast.on_when_text(upd, self.ctx), ConversationHandler.END)
        self.assertIn("Заплановано на вівторок, 08.01 о 10:00", c.sent[-1][0])
        self.assertEqual(self.bot.out, [])                                              # nothing sent yet
        self.assertEqual(await broadcast.run_due(self.bot, self.links, self.NOW + timedelta(hours=20)), 0)
        self.assertEqual(await broadcast.run_due(self.bot, self.links, self.NOW + timedelta(days=1, hours=1)), 1)
        self.assertEqual(sorted(o[0] for o in self.bot.out if o[2] == "Завтра працюємо до 18:00"), [501, 502, BARBER])
        self.assertTrue(any(o[0] == ADMIN and "Заплановане оголошення розіслано" in o[2] for o in self.bot.out))
        self.bot.out.clear()
        self.assertEqual(await broadcast.run_due(self.bot, self.links, self.NOW + timedelta(days=2)), 0)  # once
        self.assertEqual(self.bot.out, [])

    async def test_cancel_a_scheduled_one(self):
        await self.draft(ADMIN, "Акція")
        upd, c = self.update(ADMIN, msg=message(FakeChat(ADMIN), text="завтра 12:00"))
        await broadcast.on_when_text(upd, self.ctx)
        uns = [d for _, d in buttons(c.sent[-1][1]) if d.startswith("bc:uns:")][0]
        upd, _ = self.update(501, data=uns)                     # a client cannot cancel it
        await broadcast.on_unschedule(upd, self.ctx)
        upd, _ = self.update(ADMIN, data=uns)
        await broadcast.on_unschedule(upd, self.ctx)
        self.assertIn("скасовано", upd.callback_query.answers[-1])
        self.bot.out.clear()
        self.assertEqual(await broadcast.run_due(self.bot, self.links, self.NOW + timedelta(days=3)), 0)
        self.assertEqual(self.bot.out, [])

    async def test_barber_schedules_admin_approves(self):
        await self.draft(BARBER, "У суботу працюю до 21:00")
        upd, c = self.update(BARBER, data="bc:at:%d" % int(datetime(2030, 1, 9, 10, 0, tzinfo=broadcast.TZ).timestamp()))
        self.assertEqual(await broadcast.on_at(upd, self.ctx), ConversationHandler.END)
        self.assertIn("розсилка середа, 09.01 о 10:00", c.sent[-1][0])
        head = [o for o in self.bot.out if o[0] == ADMIN][0][2]
        self.assertIn("на середа, 09.01 о 10:00", head)
        ok = [d for _, d in buttons(self.bot.out[-1][3]) if d.startswith("bc:ok:")][0]
        self.bot.out.clear()
        upd, _ = self.update(ADMIN, data=ok)
        await broadcast.on_moderate(upd, self.ctx)
        self.assertFalse(any(o[0] in CLIENTS for o in self.bot.out))          # approved, not sent yet
        self.assertIn("заплановано на середа, 09.01 о 10:00", self.bot.out[-1][2])
        self.assertEqual(await broadcast.run_due(self.bot, self.links, datetime(2030, 1, 9, 10, 0, 5, tzinfo=broadcast.TZ)), 1)
        self.assertEqual(sorted(o[0] for o in self.bot.out if o[2] and o[2].startswith("У суботу")), [501, 502, ADMIN])


if __name__ == "__main__":
    unittest.main()
