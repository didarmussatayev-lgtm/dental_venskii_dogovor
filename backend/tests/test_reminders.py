"""Run from backend/: python -m unittest discover tests"""
import asyncio
import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from app import reminders as r

PHONE = "77771234567"
JID = f"{PHONE}@s.whatsapp.net"


class ClassifyReplyTest(unittest.TestCase):
    def test_replies(self):
        cases = {
            "1": "1", " 1.": "1", "1️⃣": "1", "1 спасибо": "1", "1 приду к 10:00": "1",
            "1-подтверждаю": "1", "Да, приду": "1", "ок": "1", "Подтверждаю запись": "1", "иә": "1",
            "2": "2", "хочу перенести": "2", "Не смогу прийти, перенесите пожалуйста": "2",
            "3": "3", "отмените": "3", "не приду": "3", "не буду": "3",
            "Давайте на вторник": None, "около трёх": None, "пока": None,
            "10 утра можно?": None, "15:00": None, "2 часа": None, "3 января": None, "1, 2": None,
            "не отменяйте, приду": None, "не подтверждаю": None, "приду во вторник": None,
            "1 хочу отказаться": None,
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(r._classify_reply(text), expected)


class PhoneTest(unittest.TestCase):
    def test_normalize(self):
        for raw in ("+7 777 123 45 67", "8 (777) 123-45-67", "7771234567", JID, f"{PHONE}:12@s.whatsapp.net"):
            with self.subTest(raw):
                self.assertEqual(r._normalize_phone(raw), PHONE)

    def test_sender(self):
        self.assertEqual(r._chat_phone({"remoteJid": "1@lid", "remoteJidAlt": JID}), PHONE)
        self.assertEqual(r._chat_phone({"remoteJid": "1@lid", "senderPn": JID}), PHONE)
        self.assertIsNone(r._chat_phone({"remoteJid": "1@lid"}))
        self.assertIsNone(r._chat_phone({"remoteJid": "1@g.us", "senderPn": JID}))


class ReplyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.day = date.today() + timedelta(days=2)
        self.visit = {
            "visit_id": 1, "patient_id": 2, "cabinet_id": 3, "doctor_id": 4, "status": "PLANNED",
            "visit_start": f"{self.day} 10:00:00", "visit_end": f"{self.day} 11:00:00", "note": "",
        }
        self.patient_phone = "+7 777 123 45 67"
        self.puts, self.sent = [], []
        self.put_response, self.get_error = {"result": "ok"}, None

        async def get(path, params=None):
            if self.get_error:
                raise self.get_error
            if path.startswith("/patients"):
                return {"data": {"phone": self.patient_phone}}
            visits = [self.visit, *self.more_visits]
            return {"data": [dict(v) for v in visits if v["visit_start"].startswith(params["from"])]}

        async def put(payload):
            self.puts.append(payload)
            return self.put_response

        async def send(number, text):
            self.sent.append((number, text))

        for name, value in (("_cliniccards_get", get), ("_cliniccards_put_visit", put), ("_send_whatsapp", send),
                            ("REPLY_BATCH_SECONDS", 0)):
            patcher = patch.object(r, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.more_visits = []
        for name, value in (("test_mode", False), ("database_url", "")):
            patcher = patch.object(r.settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        r._pending_confirmations.clear()
        r._inbox.clear()
        r._locks.clear()

    async def remind(self):
        await r._process_single_visit(dict(self.visit), self.day, str(self.day))
        self.sent.clear()

    async def reply(self, text, **data):
        message = {"conversation": text}
        await r.handle_incoming_whatsapp(
            {"event": "messages.upsert", "data": {"key": {"remoteJid": JID}, "message": message, **data}}
        )

    async def admin(self, message, **data):
        key = {"remoteJid": JID, "fromMe": True}
        await r.handle_incoming_whatsapp(
            {"event": "messages.upsert", "data": {"key": key, "message": message, **data}}
        )

    async def test_silent_while_admin_is_talking(self):
        for message in ({"conversation": "На какой день хотели бы перенести?"}, {"audioMessage": {}}):
            with self.subTest(message):
                await self.remind()
                await self.admin(message)
                for text in ("2", "Вторник", "Ок"):
                    await self.reply(text)
                self.assertEqual((self.puts, self.sent), ([], []))

    async def test_bot_resumes_after_pause(self):
        await self.remind()
        await self.admin({"conversation": "Здравствуйте"})
        r._pending_confirmations[PHONE][0]["admin_at"] -= r.settings.admin_pause_minutes * 60
        await self.reply("1")
        self.assertEqual(self.puts[0]["status"], "CONFIRMED")

    async def test_admin_message_before_reminder_does_not_silence(self):
        await self.remind()
        await self.admin({"conversation": "Здравствуйте"}, messageTimestamp=int(time.time()) - 600)
        await self.reply("1")
        self.assertEqual(self.puts[0]["status"], "CONFIRMED")

    async def test_reply_delivered_ahead_of_admin_message(self):
        await self.remind()
        r._pending_confirmations[PHONE][0]["sent_at"] -= 3 * 3600
        # Everything was written over two hours ago and arrives at once, the "2" first.
        start = int(time.time()) - 9000
        await asyncio.gather(
            self.reply("2", messageTimestamp=start),
            self.reply("Вторник", messageTimestamp=start + 120),
            self.admin({"conversation": "На какой день?"}, messageTimestamp=start + 60),
            self.reply("Ок", messageTimestamp=start + 180),
        )
        self.assertEqual((self.puts, self.sent), ([], []))

    async def test_batch_is_handled_as_one_reply(self):
        cases = {
            ("Здравствуйте", "1", "Время не 14.00 было?"): "CONFIRMED",
            ("1", "1"): "CONFIRMED",
            ("2", "Вторник", "Ок"): "NOT_CONFIRMED",
        }
        for texts, status in cases.items():
            with self.subTest(texts):
                self.puts.clear()
                await self.remind()
                await asyncio.gather(*map(self.reply, texts))
                self.assertEqual([p["status"] for p in self.puts], [status])
                self.assertEqual(len(self.sent), 1)

    async def test_message_during_processing_is_not_applied_twice(self):
        await self.remind()
        put = r._cliniccards_put_visit

        async def slow_put(payload):
            await asyncio.sleep(0.05)
            return await put(payload)

        async def late():
            await asyncio.sleep(0.02)
            await self.reply("что?")

        with patch.object(r, "_cliniccards_put_visit", slow_put):
            await asyncio.gather(self.reply("1"), late())
        self.assertEqual([p["status"] for p in self.puts], ["CONFIRMED"])

    async def test_message_written_before_reminder_is_not_an_answer(self):
        await self.remind()
        await self.reply("ок", messageTimestamp=int(time.time()) - 600)
        self.assertEqual((self.puts, self.sent), ([], []))
        self.assertIn(PHONE, r._pending_confirmations)

    async def test_auto_greeting_does_not_silence(self):
        await self.remind()
        await self.admin({"conversation": "Спасибо за обращение в Vienna Dental Clinic! Чем мы можем вам помочь?"})
        await self.reply("1")
        self.assertEqual(self.puts[0]["status"], "CONFIRMED")
        with patch.object(r.settings, "whatsapp_auto_greeting", ""):
            self.assertFalse(r._is_bot_text("Здравствуйте"))

    async def test_bot_messages_and_reactions_do_not_silence(self):
        await r._process_single_visit(dict(self.visit), self.day, str(self.day))
        await self.admin({"conversation": self.sent[-1][1]})
        await self.reply("что?")
        await self.admin({"extendedTextMessage": {"text": self.sent[-1][1]}})
        await self.admin({"reactionMessage": {"text": "👍"}})
        await self.reply("1")
        self.assertEqual(self.puts[-1]["status"], "CONFIRMED")

    async def test_every_bot_answer_is_recognized_as_bot(self):
        for text in (*r._BOT_ANSWERS, r._build_reminder_text("01.01.2027", "10:00")):
            self.assertTrue(r._is_bot_text(text.strip()))

    async def remind_two(self):
        self.more_visits = [dict(self.visit, visit_id=2, visit_start=f"{self.day} 12:00:00")]
        await r._process_single_visit(self.more_visits[0], self.day, str(self.day))
        await self.remind()

    async def test_one_confirms_all_visits_on_the_phone(self):
        await self.remind_two()
        await self.reply("1")
        self.assertEqual({(p["visit_id"], p["status"]) for p in self.puts}, {(1, "CONFIRMED"), (2, "CONFIRMED")})
        self.assertIn("12:00", self.sent[-1][1])
        self.assertTrue(r._is_bot_text(self.sent[-1][1]))
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(r._pending_confirmations)

    async def test_staff_decide_which_of_several_visits_to_change(self):
        for text in ("2", "3"):
            with self.subTest(text):
                self.puts.clear()
                await self.remind_two()
                await self.reply(text)
                self.assertEqual([p["status"] for p in self.puts], ["NOT_CONFIRMED"] * 2)
                self.assertIn("Нужен звонок", self.puts[0]["note"])
                self.assertEqual(self.sent, [(PHONE, r._WHICH_VISIT_TEXT)])
                self.assertFalse(r._pending_confirmations)

    async def test_one_of_two_visits_moved_by_staff(self):
        await self.remind_two()
        self.more_visits[0]["visit_start"] = f"{self.day} 17:00:00"
        await self.reply("1")
        self.assertEqual([p["visit_id"] for p in self.puts], [1])

    async def test_test_number_keeps_only_last_visit(self):
        with patch.object(r.settings, "test_mode", True), patch.object(r.settings, "test_phone_number", PHONE):
            await self.remind_two()
        await self.reply("1")
        self.assertEqual([p["visit_id"] for p in self.puts], [1])

    async def test_statuses(self):
        for text, status in (("1", "CONFIRMED"), ("2", "MOVED"), ("3", "CANCELLED")):
            with self.subTest(text):
                self.puts.clear()
                await self.remind()
                await self.reply(text)
                self.assertEqual([p["status"] for p in self.puts], [status])
                self.assertEqual(self.puts[0]["date"], str(self.day))
                self.assertEqual((self.puts[0]["time_start"], self.puts[0]["time_end"]), ("10:00", "11:00"))
                self.assertFalse(r._pending_confirmations)

    async def test_phone_stored_with_8(self):
        self.patient_phone = "8 777 123 45 67"
        await self.remind()
        await self.reply("1")
        self.assertEqual(self.puts[0]["status"], "CONFIRMED")

    async def test_visit_changed_by_staff_is_never_written(self):
        other_day = self.day + timedelta(days=3)
        changes = (
            {"visit_start": f"{other_day} 15:00:00"},
            {"visit_start": f"{self.day} 15:00:00"},
            {"status": "CANCELLED"},
            {"visit_id": 99},
        )
        original = dict(self.visit)
        for change in changes:
            for text in ("1", "2", "3", "Давайте на вторник"):
                with self.subTest(change=change, text=text):
                    self.visit = dict(original)
                    await self.remind()
                    self.visit.update(change)
                    await self.reply(text)
                    self.assertEqual(self.puts, [])
                    self.assertFalse(r._pending_confirmations)

    async def test_staff_edits_are_kept(self):
        await self.remind()
        self.visit.update(note="от админа", doctor_id=40, cabinet_id=30)
        await self.reply("1")
        put = self.puts[0]
        self.assertEqual((put["note"], put["doctor_id"], put["cabinet_id"]), ("от админа", 40, 30))

    async def test_rejected_update_is_not_reported_as_confirmed(self):
        await self.remind()
        self.put_response = {"result": "fail", "error": "x"}
        await self.reply("1")
        self.assertIn("не получилось сохранить", self.sent[-1][1])
        self.put_response = {"result": "ok"}
        await self.reply("1")
        self.assertIn("подтверждена", self.sent[-1][1])

    async def test_nothing_written_if_crm_unreadable(self):
        await self.remind()
        self.get_error = RuntimeError("down")
        await self.reply("1")
        self.assertEqual(self.puts, [])
        self.assertIn(PHONE, r._pending_confirmations)

    async def test_expired(self):
        await self.remind()
        r._pending_confirmations[PHONE][0]["date"] = str(date.today() - timedelta(days=2))
        await self.reply("1")
        self.assertEqual((self.puts, self.sent), ([], []))

    async def test_unrecognized_flags_visit_once(self):
        self.visit["note"] = "аллергия"
        await self.remind()
        await self.reply("что?")
        self.visit.update(note=self.puts[-1]["note"], status=self.puts[-1]["status"])
        await self.reply("привет")
        self.assertEqual(self.puts[-1]["status"], "NOT_CONFIRMED")
        self.assertEqual(
            self.puts[-1]["note"], "аллергия | [WhatsApp] Не распознан ответ пациента: 'привет'. Нужен звонок."
        )
        await self.reply("1")
        self.assertEqual(self.puts[-1]["status"], "CONFIRMED")


if __name__ == "__main__":
    unittest.main()
