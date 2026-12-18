"""Altegio OAuth application token (altegio.AppToken): from 30 Dec 2026 the User Token stops working."""
import os
import sys
import time
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "api"))

import altegio  # noqa: E402
from altegio import AltegioError, make_client, token_url  # noqa: E402
from altegio_fixture import fixture_client  # noqa: E402

TZ = ZoneInfo("Europe/Kyiv")
LOC = 297851


class Store:
    """A stand-in for the bot's store (the token cache shared by cold starts)."""

    def __init__(self):
        self.rec, self.saves, self.drops = None, 0, 0

    async def load(self):
        return self.rec

    async def save(self, rec, ttl):
        self.rec, self.saves = dict(rec), self.saves + 1

    async def drop(self):
        self.rec, self.drops = None, self.drops + 1

    def triple(self):
        return self.load, self.save, self.drop


class MakeClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_oauth_wins_when_configured(self):
        c = make_client({"ALTEGIO_PARTNER_TOKEN": "p", "ALTEGIO_CLIENT_ID": "id", "ALTEGIO_CLIENT_SECRET": "s",
                         "ALTEGIO_USER_TOKEN": "old"})
        try:
            self.assertEqual(c.auth_mode, "oauth")
            self.assertEqual(c.app_token.url, "https://api.alteg.io/oauth/token")
        finally:
            await c.aclose()
        c = make_client({"ALTEGIO_PARTNER_TOKEN": "p", "ALTEGIO_USER_TOKEN": "old"})
        try:
            self.assertEqual(c.auth_mode, "user_token")
            self.assertEqual(await c.auth_header(), "Bearer p, User old")
        finally:
            await c.aclose()
        self.assertIsNone(make_client({"ALTEGIO_PARTNER_TOKEN": "p"}))

    def test_token_url(self):
        self.assertEqual(token_url("https://api.alteg.io/api/v1"), "https://api.alteg.io/oauth/token")
        self.assertEqual(token_url("https://api.alteg.io/api/v1/"), "https://api.alteg.io/oauth/token")


class AppTokenTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store()
        self.client = fixture_client(oauth=True, store=self.store.triple())
        self.b = self.client.backend

    async def asyncTearDown(self):
        await self.client.aclose()

    def auths(self):
        return [r for r in self.b.requests if r[1] == "/oauth/token"]

    async def test_token_is_fetched_once_and_sent_as_user(self):
        await self.client.list_staff(LOC)
        await self.client.list_staff(LOC)
        self.assertEqual(len(self.auths()), 1)                       # reused, not one per call
        self.assertEqual(await self.client.auth_header(), "Bearer mock-partner, User app-token-1")
        self.assertEqual(self.store.rec["t"], "app-token-1")
        self.assertGreater(self.store.rec["exp"], time.time() + 3000)  # an hour minus the margin

    async def test_cold_start_reuses_the_stored_token(self):
        await self.client.list_staff(LOC)
        other = fixture_client(oauth=True, store=self.store.triple())  # a new Vercel instance
        other.backend.oauth_issued = list(self.b.oauth_issued)
        try:
            await other.list_staff(LOC)
            self.assertEqual([r for r in other.backend.requests if r[1] == "/oauth/token"], [])
            self.assertEqual(await other.auth_header(), "Bearer mock-partner, User app-token-1")
        finally:
            await other.aclose()

    async def test_rejected_token_is_replaced_and_the_call_retried_once(self):
        await self.client.list_staff(LOC)
        self.b.oauth_revoked.add("app-token-1")                         # e.g. the secret was reissued
        now = datetime.now(TZ)
        appts = await self.client.list_appointments(LOC, now, now + timedelta(days=1))
        self.assertEqual(appts, [])
        self.assertEqual(len(self.auths()), 2)
        self.assertEqual(self.store.drops, 1)
        self.assertEqual(await self.client.auth_header(), "Bearer mock-partner, User app-token-2")

    async def test_still_rejected_after_a_new_token_raises_401(self):
        self.b.oauth_revoked.update({"app-token-1", "app-token-2"})
        with self.assertRaises(AltegioError) as e:
            await self.client.list_staff(LOC)
        self.assertEqual(e.exception.status, 401)
        self.assertEqual(len(self.auths()), 2)                          # one retry, no loop

    async def test_expired_token_is_renewed(self):
        await self.client.list_staff(LOC)
        self.client.app_token._exp = time.time() - 1
        self.store.rec["exp"] = time.time() - 1
        await self.client.list_staff(LOC)
        self.assertEqual(len(self.auths()), 2)

    async def test_wrong_secret(self):
        self.b.oauth_client = ("app-id", "another-secret")
        with self.assertRaises(AltegioError) as e:
            await self.client.list_staff(LOC)
        self.assertEqual(e.exception.status, 401)
        self.assertIn("Client authentication failed", str(e.exception))

    async def test_store_down_still_works(self):
        async def broken(*a):
            raise RuntimeError("store down")
        c = fixture_client(oauth=True, store=(broken, broken, broken))
        try:
            await c.list_staff(LOC)
            await c.list_staff(LOC)
            self.assertEqual(len([r for r in c.backend.requests if r[1] == "/oauth/token"]), 1)  # memory cache
        finally:
            await c.aclose()

    async def test_bookings_work_over_oauth(self):
        b = self.b
        start = (datetime.now(TZ) + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        b.add_appointment(LOC, 875690, start, phone="+380671234567", name="Тарас")
        appts = await self.client.list_appointments(LOC, start - timedelta(hours=1), start + timedelta(hours=2))
        self.assertEqual([a.client_name for a in appts], ["Тарас"])
        self.assertIsNone(self.client._user)                                     # no user token at all
        self.assertTrue((await self.client.auth_header()).endswith("User app-token-1"))


if __name__ == "__main__":
    unittest.main()
