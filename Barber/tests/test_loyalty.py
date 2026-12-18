"""Health alerts, the weekly report, barbers' works, bring-a-friend and birthday bonuses."""
import json
import os
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "api"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["ARCADE_DEV"] = "1"
for k in ("DATABASE_URL", "POSTGRES_URL", "ARCADE_DATABASE_URL", "UPSTASH_REDIS_REST_URL", "KV_REST_API_URL"):
    os.environ.pop(k, None)

import _kv  # noqa: E402
import analytics  # noqa: E402
import bonuses  # noqa: E402
import health  # noqa: E402
import portfolio  # noqa: E402
from altegio import AltegioError  # noqa: E402
from altegio_fixture import fixture_client  # noqa: E402
from fakes import FakeChat, FakeContext, FakeQuery, FakeUpdate, buttons  # noqa: E402
from linkstore import LinkStore  # noqa: E402
from telegram.ext import ConversationHandler  # noqa: E402

TZ = ZoneInfo("Europe/Kyiv")
LOC, IGOR = 297851, 875690
LOCATIONS = {LOC: "вул. Володимира Великого, 75"}
ADMIN, BARBER, ALICE, BOB = 1051263236, 777, 501, 502


class Bot:
    def __init__(self):
        self.out = []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.out.append((chat_id, text, reply_markup))

    async def send_photo(self, chat_id, photo, caption=None, reply_markup=None, **kw):
        self.out.append((chat_id, "photo:%s:%s" % (photo, caption or ""), reply_markup))

    async def send_media_group(self, chat_id, media, **kw):
        self.out.append((chat_id, "album:%d" % len(media), None))


class Env(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _kv._memory = None
        self.links = LinkStore(memory=True)
        self.bot = Bot()
        self.client = fixture_client()
        self.ctx = FakeContext({"altegio": self.client, "links": self.links, "locations": LOCATIONS, "main_menu": "MENU"})
        self.ctx.bot = self.bot
        self.env = mock.patch.dict(os.environ, {"ADMIN_CHAT_IDS": str(ADMIN), "NOTIFY_CHAT_IDS": "admins"})
        self.env.start()

    async def asyncTearDown(self):
        self.env.stop()
        await self.client.aclose()


class HealthTests(Env):
    async def test_dead_user_token_is_announced_once_then_fixed(self):
        now = datetime(2030, 1, 7, 11, 0, tzinfo=TZ)
        real = self.client.list_appointments

        async def refused(*a, **k):
            raise AltegioError("No user ID specified", 401)
        self.client.list_appointments = refused
        st = await health.check(self.client, LOCATIONS, self.bot, now)
        self.assertEqual((st["altegio_user"], st["altegio_partner"], st["db"]), ("error", "ok", "ok"))
        self.assertEqual([c for c, *_ in self.bot.out], [ADMIN])
        self.assertIn("Altegio не приймає ключ доступу", self.bot.out[0][1])
        await health.check(self.client, LOCATIONS, self.bot, now + timedelta(minutes=30))
        self.assertEqual(len(self.bot.out), 1)                          # not again before 14:00
        await health.check(self.client, LOCATIONS, self.bot, now.replace(hour=15))
        self.assertEqual(len(self.bot.out), 2)                          # still broken: once more after 14:00
        await health.check(self.client, LOCATIONS, self.bot, now.replace(hour=18))
        self.assertEqual(len(self.bot.out), 2)                          # twice a day at most
        self.assertIn("Не працює: Altegio (записи)", health.status_line(st))
        self.client.list_appointments = real
        await health.check(self.client, LOCATIONS, self.bot, now.replace(hour=19))
        self.assertIn("знову працює", self.bot.out[-1][1])
        n = len(self.bot.out)
        await health.check(self.client, LOCATIONS, self.bot, now.replace(hour=20))
        self.assertEqual(len(self.bot.out), n)                          # "fixed" only once
        self.assertEqual(health.status_line({"db": "ok", "altegio_user": "ok"}), "✅ Бот: Altegio і база працюють")

    async def test_report_from_a_client_action(self):
        await health.report(self.bot, AltegioError("forbidden", 403))
        await health.report(self.bot, AltegioError("busy", 422))           # not an outage
        self.assertEqual(len(self.bot.out), 1)


class WeeklyTests(unittest.TestCase):
    def test_last_full_week(self):
        p = analytics.period("lastweek", date(2026, 12, 7))  # Monday
        self.assertEqual((p["first"], p["last"], p["prev_first"], p["prev_last"]),
                         (date(2026, 11, 30), date(2026, 12, 6), date(2026, 11, 23), date(2026, 11, 29)))
        p = analytics.period("lastweek", date(2026, 12, 10))  # Thursday: still the last full week
        self.assertEqual(p["first"], date(2026, 11, 30))


class WeeklyTextTests(Env):
    async def test_report_text(self):
        import weekly
        now = datetime.now(TZ)
        b = self.client.backend
        last_mon = now.date() - timedelta(days=now.weekday() + 7)
        b.add_appointment(LOC, IGOR, datetime(last_mon.year, last_mon.month, last_mon.day, 11, tzinfo=TZ), phone="+380670000001",
                          attendance=1, services=[{"id": 1, "title": "Стрижка", "cost": 700}])
        b.set_overall(LOC, income=700, avg_check=700, occupancy=40, new_clients=1)
        text = await weekly.text(self.client, LOCATIONS, now)
        self.assertIn("📈 Тиждень %s" % last_mon.strftime("%d.%m"), text)
        self.assertIn("Візитів: 1", text)
        self.assertIn("🏆 Майстри", text)
        self.assertIn("Ігор Халай — 700 ₴", text)


class PortfolioTests(Env):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.links._pipe(["HSET", "bb:team_chat", str(BARBER), str(IGOR)])
        self.p = mock.patch("team._kvs", self.links._pipe)
        self.p.start()

    async def asyncTearDown(self):
        self.p.stop()
        await super().asyncTearDown()

    def upd(self, chat, data=None, msg=None):
        c = FakeChat(chat)
        return FakeUpdate(c, chat, query=FakeQuery(data) if data else None, message=msg), c

    async def test_add_moderate_show(self):
        self.assertEqual(await portfolio.button_row(self.links, LOC, IGOR, "Ігор Халай"), [])
        upd, _ = self.upd(BARBER)
        self.assertEqual(await portfolio.start(upd, self.ctx), portfolio.PHOTO)
        msg = SimpleNamespace(photo=[SimpleNamespace(file_id="s"), SimpleNamespace(file_id="W1")], caption="фейд")
        upd, c = self.upd(BARBER, msg=msg)
        self.assertEqual(await portfolio.on_photo(upd, self.ctx), ConversationHandler.END)
        self.assertIn("перевірку", c.sent[-1][0])
        chat, text, markup = self.bot.out[-1]
        self.assertEqual((chat, text), (ADMIN, "photo:W1:🖼 Ігор Халай додає роботу: «фейд»"))
        ok = [d for _, d in buttons(markup) if d.startswith("pf:ok:")][0]
        upd, _ = self.upd(BARBER, data=ok)                                  # a barber cannot approve
        await portfolio.on_moderate(upd, self.ctx)
        self.assertEqual(await portfolio.works(self.links, IGOR), [])
        upd, _ = self.upd(ADMIN, data=ok)
        await portfolio.on_moderate(upd, self.ctx)
        self.assertEqual([w["photo"] for w in await portfolio.works(self.links, IGOR)], ["W1"])
        self.assertIn("додано", self.bot.out[-1][1])
        row = await portfolio.button_row(self.links, LOC, IGOR, "Ігор Халай")
        self.assertEqual(buttons({"inline_keyboard": row} and __import__("telegram").InlineKeyboardMarkup(row)),
                         [("🖼 Роботи Ігор", "wk:%d:%d" % (LOC, IGOR))])
        upd, c = self.upd(ALICE, data="wk:%d:%d" % (LOC, IGOR))
        await portfolio.on_show(upd, self.ctx)
        self.assertEqual(self.bot.out[-1][:2], (ALICE, "photo:W1:фейд"))
        self.assertIn(("📅 Записатися до Ігор", "bk:go:%d:%d" % (LOC, IGOR)), buttons(c.sent[-1][1]))
        self.assertFalse(any(d.startswith("pf:del") for _, d in buttons(c.sent[-1][1])))  # clients cannot delete
        upd, c = self.upd(ADMIN, data="pf:del:%d:0" % IGOR)
        await portfolio.on_delete(upd, self.ctx)
        self.assertEqual(await portfolio.works(self.links, IGOR), [])


class ReferralTests(Env):
    async def test_friend_and_inviter_get_ten_percent(self):
        code = await bonuses.ref_code(self.links, ALICE)
        self.assertEqual(await bonuses.ref_code(self.links, ALICE), code)        # stable
        self.assertIsNone(await bonuses.attach(self.bot, self.links, ALICE, code, True))  # not yourself
        self.assertIsNone(await bonuses.attach(self.bot, self.links, BOB, code, False))   # not an old user
        self.assertEqual(await bonuses.attach(self.bot, self.links, BOB, code, True), ALICE)
        self.assertEqual((await bonuses.best(self.links, BOB))["pct"], 10)
        self.assertEqual(await bonuses.best(self.links, ALICE), None)               # not until Bob books
        self.assertEqual(await bonuses.attach(self.bot, self.links, BOB, code, True), None)  # once
        self.assertEqual(await bonuses.after_booking(self.bot, self.links, BOB), ALICE)
        self.assertEqual((await bonuses.best(self.links, ALICE))["kind"], "ref_inviter")
        self.assertIsNone(await bonuses.after_booking(self.bot, self.links, BOB))  # the inviter is paid once
        self.assertIn("Ваш друг записався", self.bot.out[-1][1])

    async def test_bonus_goes_into_the_booking_and_back_on_cancel(self):
        b = await bonuses.add(self.links, BOB, "birthday", 15, "подарунок на день народження", 7)
        await bonuses.add(self.links, BOB, "ref_friend", 10, "перший візит за запрошенням друга", 60)
        best = await bonuses.best(self.links, BOB)
        self.assertEqual(best["pct"], 15)
        import booking
        self.assertIn("🎁 Знижка −15%: подарунок на день народження", booking._comment({"bonus": best}))
        await bonuses.consume(self.links, BOB, best, appt_id=42)
        self.assertEqual([x["pct"] for x in await bonuses.active(self.links, BOB)], [10])
        self.assertEqual((await bonuses.restore(self.links, 42))["pct"], 15)
        self.assertEqual(sorted(x["pct"] for x in await bonuses.active(self.links, BOB)), [10, 15])
        self.assertIsNone(await bonuses.restore(self.links, 42))
        del b

    async def test_expired_bonus_is_ignored(self):
        await self.links._pipe(["SET", "bb:bonus:%d" % BOB, json.dumps([{"kind": "x", "pct": 50, "why": "old", "until": int(time.time()) - 5, "at": 1}])])
        self.assertIsNone(await bonuses.best(self.links, BOB))

    async def test_screen(self):
        text, markup = await bonuses.screen(self.links, BOB)
        self.assertIn("Приведи друга", text)
        self.assertIn("https://t.me/custom_true_bot?start=ref_", text)
        self.assertIn("🎂 День народження: не вказано", text)
        datas = [d for _, d in buttons(markup)]
        self.assertIn("bd:set", datas)
        self.assertTrue(markup.inline_keyboard[0][0].url.startswith("https://t.me/share/url?url="))


class BirthdayTests(Env):
    def test_parse(self):
        self.assertEqual(bonuses.parse_day("14.03"), "03-14")
        self.assertEqual(bonuses.parse_day("29/02"), "02-29")
        self.assertIsNone(bonuses.parse_day("31.02"))
        self.assertIsNone(bonuses.parse_day("завтра"))

    async def test_set_once_and_greet_on_the_day(self):
        upd = FakeUpdate(FakeChat(BOB), BOB, query=FakeQuery("bd:set"))
        self.assertEqual(await bonuses.on_bd_start(upd, self.ctx), bonuses.DATE)
        replies = []
        msg = SimpleNamespace(text="14.03", reply_text=lambda t, **k: replies.append(t) or _noop())
        self.assertEqual(await bonuses.on_bd_text(FakeUpdate(FakeChat(BOB), BOB, message=msg), self.ctx), ConversationHandler.END)
        self.assertIn("Записали: 14.03", replies[-1])
        c = FakeChat(BOB)
        self.assertEqual(await bonuses.on_bd_start(FakeUpdate(c, BOB, query=FakeQuery("bd:set")), self.ctx), ConversationHandler.END)
        self.assertIn("вже вказано", c.sent[-1][0])
        # set long enough ago; greeted at 10:xx on the day, once
        day = datetime(datetime.now(TZ).year + 1, 3, 14, 9, 0, tzinfo=TZ)
        await self.links._pipe(["HSET", "bb:bdays", str(BOB), json.dumps({"d": "03-14", "set": int(time.time()) - 30 * 86400})],
                               ["HSET", "bb:bdays", str(ALICE), json.dumps({"d": "03-14", "set": int(day.timestamp()) - 3 * 86400})])  # 3 days before: no
        self.assertEqual(await bonuses.run_birthdays(self.bot, self.links, day), 0)                    # 09:00: not yet
        self.assertEqual(await bonuses.run_birthdays(self.bot, self.links, day.replace(hour=10)), 1)
        self.assertEqual(self.bot.out[-1][0], BOB)
        self.assertIn("З днем народження", self.bot.out[-1][1])
        self.assertEqual((await bonuses.best(self.links, BOB))["pct"], 15)
        self.assertEqual(await bonuses.run_birthdays(self.bot, self.links, day.replace(hour=10, minute=30)), 0)

    async def test_feb29_on_a_common_year(self):
        await self.links._pipe(["HSET", "bb:bdays", str(BOB), json.dumps({"d": "02-29", "set": 0})])
        self.assertEqual(await bonuses.run_birthdays(self.bot, self.links, datetime(2031, 2, 28, 10, 5, tzinfo=TZ)), 1)

    async def test_no_greeting_after_opt_out(self):
        await self.links._pipe(["HSET", "bb:bdays", str(BOB), json.dumps({"d": "05-01", "set": 0})],
                               ["SET", "bb:newsoff:%d" % BOB, "1"])
        self.assertEqual(await bonuses.run_birthdays(self.bot, self.links, datetime(2031, 5, 1, 10, 5, tzinfo=TZ)), 0)


async def _noop():
    return None


if __name__ == "__main__":
    unittest.main()
