"""Needs a throwaway database: TEST_DATABASE_URL=postgresql://... python -m unittest discover tests"""
import os
import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from app import reminders as r
from app import store

URL = os.environ.get("TEST_DATABASE_URL", "")
PHONE = "77771234567"


def pending(visit_id, day):
    return {"visit_id": visit_id, "date": str(day), "time_start": "10:00", "sent_at": time.time()}


class StoreTest(unittest.IsolatedAsyncioTestCase):
    def use(self, url):
        for patcher in (patch.object(store.settings, "database_url", url),
                        patch.object(store.settings, "test_mode", False),
                        patch.object(store, "LOAD_ATTEMPTS", 1)):
            patcher.start()
            self.addCleanup(patcher.stop)
        r._pending_confirmations.clear()

    async def restart(self):
        r._pending_confirmations.clear()
        await r.restore_pending()

    @unittest.skipUnless(URL, "TEST_DATABASE_URL is not set")
    async def test_survives_restart(self):
        self.use(URL)
        await store._run("DROP TABLE IF EXISTS pending_confirmations")
        await self.restart()
        future = date.today() + timedelta(days=2)
        first, second, old = pending(1, future), pending(2, future), pending(3, date.today() - timedelta(days=2))
        for item in (first, second, old):
            await r._remember(PHONE, item)
        key = {"remoteJid": f"{PHONE}@s.whatsapp.net"}
        await r._note_admin_message(key, {"conversation": "Привет"}, "Привет", time.time())
        self.assertIn("admin_at", first)

        await self.restart()
        saved = sorted(r._pending_confirmations[PHONE], key=lambda item: item["visit_id"])
        self.assertEqual(saved, [first, second])

        await r._forget(PHONE, saved[0])
        await self.restart()
        self.assertEqual(r._pending_confirmations, {PHONE: [second]})

    async def test_works_without_database(self):
        self.use("postgresql://nobody@127.0.0.1:1/none")
        await self.restart()
        item = pending(1, date.today() + timedelta(days=2))
        await r._remember(PHONE, item)
        self.assertEqual(r._pending_confirmations, {PHONE: [item]})


if __name__ == "__main__":
    unittest.main()
