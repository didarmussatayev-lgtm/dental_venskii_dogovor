from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import settings

logger = logging.getLogger(__name__)

CLINIC_ADDRESS = "г.Астана, ул.А.Бокейхана 29 Б"
CLINIC_2GIS_LINK = "https://2gis.kz/astana/geo/70000001050084675"
CLINIC_INSTAGRAM = "https://instagram.com/vienna_dental?utm_medium=copy_link"
CLINIC_SITE = "https://go.2gis.com/sfdj62"

# Delay between sending to different patients, to avoid looking like bulk/bot activity.
SEND_DELAY_SECONDS = 3
# Delay before a single retry if a send fails (e.g. transient session drop).
RETRY_DELAY_SECONDS = 8
# How long to collect a patient's messages before acting on them. After a connection
# drop Evolution API delivers everything it missed within a few seconds, the patient's
# reply often ahead of the admin's message that already dealt with it.
REPLY_BATCH_SECONDS = 15

# In-memory store: normalized phone -> pending visit info awaiting patient's reply.
# NOTE: this is cleared on every process restart. Since reminders are sent in the
# morning and replies are expected the same day, this is usually fine, but if
# Railway restarts the container mid-day, pending confirmations are lost.
# For stronger durability, swap this dict for Redis or a small DB table.
_pending_confirmations: dict[str, dict[str, Any]] = {}


def _normalize_phone(raw: str) -> str:
    """Bring a phone or WhatsApp JID to the '77771234567' form.

    Kazakhstan numbers are often stored as '8 777 ...' or without a country
    code, while WhatsApp always reports them as '7777...'.
    """
    # 'number:device@server' -> 'number'
    digits = re.sub(r"\D", "", raw.split("@")[0].split(":")[0])
    if len(digits) == 11 and digits.startswith("8"):
        return "7" + digits[1:]
    if len(digits) == 10 and digits.startswith("7"):
        return "7" + digits
    return digits


def _chat_phone(key: dict) -> str | None:
    """Phone of the patient whose chat the message is in, or None if WhatsApp gave us no real number.

    WhatsApp may put a hidden '...@lid' id in remoteJid. The real number is then
    in another field, whose name depends on the Evolution API version.
    """
    remote_jid = key.get("remoteJid") or ""
    if remote_jid.endswith(("@g.us", "@broadcast", "@newsletter")):
        return None
    # In our own messages senderPn is the clinic's number, not the patient's.
    sender = None if key.get("fromMe") else key.get("senderPn")
    for jid in (remote_jid, key.get("remoteJidAlt"), sender):
        if jid and not jid.endswith("@lid"):
            return _normalize_phone(jid)
    logger.warning("Message in chat %s has no phone number, ignored", remote_jid)
    return None


async def _cliniccards_get(path: str, params: dict | None = None) -> dict:
    url = f"{settings.cliniccards_base_url}{path}"
    headers = {"Token": settings.cliniccards_token}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        return resp.json()


async def _cliniccards_put_visit(payload: dict) -> dict:
    url = f"{settings.cliniccards_base_url}/visits"
    headers = {"Token": settings.cliniccards_token, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.put(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        # ClinicCards can return HTTP 200 even when the update silently failed —
        # the real outcome is in the JSON body's "result"/"error" fields.
        if isinstance(data, dict) and data.get("result") == "fail":
            logger.error("ClinicCards PUT /visits reported failure despite HTTP 200: %s", data)
        else:
            logger.info("ClinicCards PUT /visits response: %s", data)
        return data


async def _send_whatsapp(number: str, text: str, _retry: bool = True) -> None:
    url = f"{settings.evolution_api_url}/message/sendText/{settings.evolution_instance}"
    headers = {"Content-Type": "application/json", "apikey": settings.evolution_api_key}
    body = {"number": number, "text": text}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, headers=headers, json=body)
        if resp.status_code >= 400:
            logger.error("Evolution API send failed for %s: %s %s", number, resp.status_code, resp.text)
            if _retry:
                logger.info("Retrying send to %s in %s seconds...", number, RETRY_DELAY_SECONDS)
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                await _send_whatsapp(number, text, _retry=False)
                return
        resp.raise_for_status()


_REMINDER_INTRO = "Добрый вечер, у вас запланирована запись на завтра:"
_TEST_PREFIX = "[ТЕСТ, реальный получатель:"


def _build_reminder_text(visit_date: str, time_start: str) -> str:
    return (
        f"{_REMINDER_INTRO}\n"
        f"🗓️ дата: {visit_date}\n"
        f"⏰ время: {time_start} ч\n"
        f"📍 Наш адрес: {CLINIC_ADDRESS}\n"
        f"{CLINIC_2GIS_LINK}\n"
        f"Инстаграм: {CLINIC_INSTAGRAM}\n"
        f"Сайт: {CLINIC_SITE}\n"
        "Подтвердите свою запись пожалуйста, отправить соответствующую цифру\n"
        "1 - подтверждаю\n"
        "2 - хочу перенести\n"
        "3 - хочу отказаться"
    )


async def send_daily_reminders() -> None:
    """Fetch tomorrow's visits, send WhatsApp reminders, and remember them for later confirmation."""
    tomorrow = date.today() + timedelta(days=1)
    date_str = tomorrow.strftime("%Y-%m-%d")
    logger.info("Reminders job: fetching visits for %s", date_str)

    try:
        visits_resp = await _cliniccards_get("/visits", params={"from": date_str, "to": date_str})
    except Exception:
        logger.exception("Failed to fetch visits for %s", date_str)
        return

    visits = visits_resp.get("data", [])
    logger.info("Found %d visits for %s", len(visits), date_str)

    for i, visit in enumerate(visits):
        try:
            await _process_single_visit(visit, tomorrow, date_str)
        except Exception:
            logger.exception("Failed to process visit %s", visit.get("visit_id") or visit.get("id"))

        if i < len(visits) - 1:
            await asyncio.sleep(SEND_DELAY_SECONDS)


def _extract_time(value: str) -> str:
    """'2026-08-22 14:00:00' -> '14:00'. Passes through already-short values like '14:00' unchanged."""
    if not value:
        return ""
    time_part = value.split(" ")[-1] if " " in value else value
    return time_part[:5]  # 'HH:MM' out of 'HH:MM:SS' or 'HH:MM'



async def _process_single_visit(visit: dict, tomorrow: date, date_str: str) -> None:
    patient_id = visit.get("patient_id")
    visit_id = visit.get("visit_id") or visit.get("id")
    status = visit.get("status", "")

    if status != "PLANNED":
        logger.info(
            "Visit %s already has status %s (not PLANNED) — skipping reminder", visit_id, status
        )
        return

    cabinet_id = visit.get("cabinet_id")
    doctor_id = visit.get("doctor_id")
    time_start_raw = visit.get("visit_start") or visit.get("time_start")
    time_end_raw = visit.get("visit_end") or visit.get("time_end")
    time_start = _extract_time(time_start_raw or "")
    time_end = _extract_time(time_end_raw or "")

    if not patient_id:
        logger.warning("Visit %s has no patient_id, skipping", visit_id)
        return

    patient_resp = await _cliniccards_get(f"/patients/{patient_id}")
    patient_data = patient_resp.get("data", patient_resp)
    if isinstance(patient_data, list):
        patient = patient_data[0] if patient_data else {}
    else:
        patient = patient_data
    phone = patient.get("phone") or patient.get("mobile")
    if not phone:
        logger.warning("Patient %s has no phone, skipping visit %s", patient_id, visit_id)
        return

    normalized_phone = _normalize_phone(phone)
    display_date = tomorrow.strftime("%d.%m.%Y")
    text = _build_reminder_text(display_date, time_start)

    # TEST MODE: send everything to a single test number instead of real patients.
    # Set settings.test_mode = False (env var TEST_MODE=false) to go live.
    send_to = normalized_phone
    if settings.test_mode:
        if not settings.test_phone_number:
            logger.warning("TEST_MODE is on but TEST_PHONE_NUMBER is not set — skipping send")
            return
        send_to = _normalize_phone(settings.test_phone_number)
        text = f"{_TEST_PREFIX} {normalized_phone}]\n\n{text}"

    sent_at = time.time()
    await _send_whatsapp(send_to, text)

    # Pending confirmation is still keyed by whoever will actually reply (send_to),
    # so that replying 1/2/3 from the test number updates the correct real visit.
    _pending_confirmations[send_to] = {
        "visit_id": visit_id,
        "patient_id": patient_id,
        "cabinet_id": cabinet_id,
        "doctor_id": doctor_id,
        "date": date_str,
        "time_start": time_start,
        "time_end": time_end,
        "sent_at": sent_at,
    }
    logger.info(
        "Reminder sent to %s (real patient phone: %s, test_mode=%s) for visit %s",
        send_to, normalized_phone, settings.test_mode, visit_id,
    )


def start_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=settings.clinic_timezone)
    scheduler.add_job(send_daily_reminders, CronTrigger(hour=12, minute=0))
    scheduler.start()
    logger.info("Reminder scheduler started — daily at 17:00 %s", settings.clinic_timezone)
    return scheduler


# Statuses in which a patient's reply may still change the visit. Anything else
# (cancelled, moved, completed...) was set deliberately and must not be overwritten.
_OPEN_STATUSES = {"PLANNED", "NOT_CONFIRMED", "CONFIRMED"}


async def _fetch_unchanged_visit(pending: dict) -> dict | None:
    """Current state of the visit, or None if staff changed it after the reminder.

    PUT /visits needs the full visit including date and time, so writing back what
    we remembered at reminder time would undo any reschedule made since then.
    Raises if ClinicCards can't be read.
    """
    day = pending["date"]
    response = await _cliniccards_get("/visits", params={"from": day, "to": day})
    visits = response.get("data") if isinstance(response, dict) else None
    if not isinstance(visits, list) or response.get("result") == "fail":
        raise RuntimeError(f"Unexpected ClinicCards response: {response}")

    for visit in visits:
        if str(visit.get("visit_id") or visit.get("id")) != str(pending["visit_id"]):
            continue
        start = visit.get("visit_start") or visit.get("time_start") or ""
        same_day = " " not in start or start.split(" ")[0] == day
        if (
            same_day
            and _extract_time(start) == pending["time_start"]
            and visit.get("status") in _OPEN_STATUSES
        ):
            return visit
        return None
    return None  # no longer on that day: moved or deleted


async def _update_visit_status(pending: dict, visit: dict, status: str, note: str | None = None) -> bool:
    """Write the status using fresh visit data. True only if ClinicCards accepted it."""
    end = visit.get("visit_end") or visit.get("time_end") or ""
    payload = {
        "visit_id": pending["visit_id"],
        "note": (visit.get("note") or "") if note is None else note,
        "status": status,
        "patient_id": visit.get("patient_id") or pending["patient_id"],
        "cabinet_id": visit.get("cabinet_id") or pending["cabinet_id"],
        "doctor_id": visit.get("doctor_id") or pending["doctor_id"],
        "date": pending["date"],
        "time_start": pending["time_start"],
        "time_end": _extract_time(end) or pending["time_end"],
    }
    try:
        response = await _cliniccards_put_visit(payload)
    except Exception:
        logger.exception("Failed to update visit %s to status %s", pending["visit_id"], status)
        return False
    if isinstance(response, dict) and response.get("result") == "fail":
        logger.error(
            "Visit %s status update to %s was rejected by ClinicCards: %s",
            pending["visit_id"], status, response.get("error"),
        )
        return False
    logger.info("Visit %s status updated to %s", pending["visit_id"], status)
    return True


def _is_expired(pending: dict) -> bool:
    """A reply only makes sense until the visit starts (clinic local time)."""
    now = datetime.now(ZoneInfo(settings.clinic_timezone)).strftime("%Y-%m-%d %H:%M")
    return now >= f"{pending['date']} {pending['time_start'] or '23:59'}"


# Keyword patterns for recognizing intent even when the patient doesn't reply
# with a bare digit — e.g. "1 подтверждаю", "подтверждаю запись", "да, приду".
# Includes both Russian and Kazakh variations.
_CONFIRM_KEYWORDS = (
    "подтвержда", "подтвержаю", "confirm",
    # Kazakh
    "растаймын", "келісемін", "келемін", "қуаттаймын",
)
# Short words that must match whole: "да" must not match "давайте", "ок" - "около".
_CONFIRM_WORDS = re.compile(r"\b(да|ок|окей|приду|буду|иә|макул|мақұл)\b")
_MOVE_KEYWORDS = (
    "перенес", "перенос", "перенести", "перенесите", "reschedule", "другое время", "другой день",
    # Kazakh
    "ауыстыр", "басқа уақыт", "кейінге қалдыр",
)
_CANCEL_KEYWORDS = (
    "отказ", "откажусь", "отказываюсь", "отмен", "cancel", "не приду", "не буду", "не смогу", "не получится",
    # Kazakh
    "бас тарт", "келмеймін", "болмайды",
)


# "не отменяйте", "не надо переносить", "не подтверждаю": too ambiguous to act on.
_NEGATED = re.compile(r"\bне\s+(?:(?:надо|нужно)\s+)?(?:отмен|отказ|перенос|перенес|подтвержд)")
# A question or a weekday next to "да"/"приду" usually means another time is discussed.
_UNCLEAR_CONFIRM = re.compile(r"\?|\b(понедельник|вторник|сред[ауы]|четверг|пятниц|суббот|воскресень)")
# "2 часа", "3 января": the number is a time or a date, not a menu option.
_TIME_OR_DATE = re.compile(
    r"\d|\?|\b(час|мин|утра|дня|вечера|числ|январ|феврал|март|апрел|ма[йя]\b|июн|июл"
    r"|август|сентябр|октябр|ноябр|декабр)"
)


def _classify_reply(text: str) -> str | None:
    """Return '1', '2', or '3' based on the reply, or None if it isn't clear.

    None makes the bot ask again, which is much cheaper than a wrong status.
    """
    lowered = text.strip().lower()
    match = re.match(r"([123])(?!\d|[.:,]\d)", lowered)
    if not match:
        return _classify_words(lowered)

    digit, rest = match.group(1), lowered[1:]
    by_words = _classify_words(rest)
    if by_words:
        return digit if by_words == digit else None
    if _NEGATED.search(rest) or _TIME_OR_DATE.search(rest):
        return None
    return digit


def _classify_words(lowered: str) -> str | None:
    if _NEGATED.search(lowered):
        return None
    # Move goes first: "не смогу прийти, перенесите" is a reschedule, not a cancellation.
    if _contains_keyword(lowered, _MOVE_KEYWORDS):
        return "2"
    if _contains_keyword(lowered, _CANCEL_KEYWORDS):
        return "3"
    if _contains_keyword(lowered, _CONFIRM_KEYWORDS) or _CONFIRM_WORDS.search(lowered):
        return None if _UNCLEAR_CONFIRM.search(lowered) else "1"
    return None


def _contains_keyword(lowered: str, keywords: tuple[str, ...]) -> bool:
    """True if any keyword (possibly a word stem) starts at a word boundary."""
    return any(re.search(r"(?<!\w)" + re.escape(kw), lowered) for kw in keywords)


# reply digit -> (ClinicCards status, answer to the patient once it is saved)
_REPLY_ACTIONS = {
    "1": ("CONFIRMED", "Спасибо! Ваша запись подтверждена. Ждём вас ✅"),
    "2": ("MOVED", "Хорошо, свяжитесь с нами по телефону клиники, чтобы перенести запись."),
    "3": ("CANCELLED", "Ваша запись отменена. Будем рады видеть вас в другой раз!"),
}
_UNRECOGNIZED_FLAG = re.compile(
    r"(?: \| )?\[WhatsApp\] Не распознан ответ пациента: .*?Нужен звонок\.", re.DOTALL
)


_ALREADY_CHANGED_TEXT = (
    "Ваша запись уже была изменена после отправки напоминания. "
    "Чтобы уточнить дату и время, пожалуйста, свяжитесь с клиникой."
)
_UNRECOGNIZED_TEXT = (
    "Извините, не поняла ваш ответ 🙏 Пожалуйста, отправьте цифру:\n"
    "1 - подтверждаю\n"
    "2 - хочу перенести\n"
    "3 - хочу отказаться"
)
_NOT_SAVED_TEXT = (
    "Извините, не получилось сохранить ваш ответ. "
    "Пожалуйста, отправьте его ещё раз чуть позже или позвоните в клинику."
)
_BOT_ANSWERS = {
    _ALREADY_CHANGED_TEXT, _UNRECOGNIZED_TEXT, _NOT_SAVED_TEXT,
    *(answer for _, answer in _REPLY_ACTIONS.values()),
}
# Things WhatsApp delivers as "messages" that don't mean an admin joined the chat.
_SERVICE_MESSAGE_KEYS = {
    "protocolMessage", "reactionMessage", "senderKeyDistributionMessage", "messageContextInfo",
}


def _is_bot_text(text: str) -> bool:
    """The bot shares its number with staff, so its own messages come back as fromMe too.

    They are told apart by text, which also works after a restart. The automatic
    greeting of WhatsApp Business is not an admin either.
    """
    greeting = settings.whatsapp_auto_greeting.strip()
    if greeting and text.startswith(greeting):
        return True
    return text in _BOT_ANSWERS or text.startswith((_REMINDER_INTRO, _TEST_PREFIX))


def _message_time(data: dict) -> float:
    """When the message was written. Webhooks can arrive much later than that."""
    now = time.time()
    try:
        return min(float(data.get("messageTimestamp")), now)
    except (TypeError, ValueError):
        return now


def _note_admin_message(key: dict, message: dict, text: str, written_at: float) -> None:
    """Remember that a staff member wrote to the patient after the reminder."""
    if _is_bot_text(text) or not set(message) - _SERVICE_MESSAGE_KEYS:
        return
    phone = _chat_phone(key)
    pending = _pending_confirmations.get(phone) if phone else None
    # Messages from before the reminder must not block the answer to it.
    if pending and written_at >= pending["sent_at"]:
        pending["admin_at"] = max(written_at, pending.get("admin_at", 0))
        logger.info(
            "Admin wrote to %s, bot is silent there for %s min", phone, settings.admin_pause_minutes
        )


def _is_left_to_admin(pending: dict, written_at: float) -> bool:
    """True for replies written before the admin's last message or during the pause after it.

    Compares when messages were written, not when they reached us, so that late
    delivery neither shortens nor stretches the pause.
    """
    admin_at = pending.get("admin_at")
    return admin_at is not None and written_at < admin_at + settings.admin_pause_minutes * 60


def _classify_replies(texts: list[str]) -> str | None:
    """Intent of several messages taken together, or None if there is none or they contradict.

    "2", "Вторник", "Ок": the "Ок" must not confirm the visit the patient wants to move.
    """
    digits = {digit for digit in map(_classify_reply, texts) if digit}
    return digits.pop() if len(digits) == 1 else None


async def handle_incoming_whatsapp(payload: dict) -> None:
    """Process an incoming Evolution API webhook payload (messages.upsert event)."""
    event = str(payload.get("event", "")).lower()
    if event != "messages.upsert":
        return

    data = payload.get("data", {})
    key = data.get("key", {})
    message = data.get("message") or {}
    text = (
        message.get("conversation")
        or (message.get("extendedTextMessage") or {}).get("text")
        or ""
    ).strip()

    written_at = _message_time(data)
    if key.get("fromMe"):
        _note_admin_message(key, message, text, written_at)
        return

    if not text:
        return
    phone = _chat_phone(key)
    if not phone:
        return

    pending = _pending_confirmations.get(phone)
    if not pending:
        logger.info("Received '%s' from %s but no pending confirmation found", text, phone)
        return
    # Whole seconds, because that is how WhatsApp reports message time.
    if written_at < int(pending["sent_at"]):
        logger.info("Message '%s' from %s was written before the reminder, ignored", text, phone)
        return

    delay = time.time() - written_at
    if delay > 60:
        logger.warning("Reply from %s was delivered to us %d s after it was written", phone, delay)

    # The first message waits for the rest and then handles them all at once.
    inbox = pending.setdefault("inbox", [])
    inbox.append((written_at, text))
    if len(inbox) > 1:
        return
    await asyncio.sleep(REPLY_BATCH_SECONDS)
    async with pending.setdefault("lock", asyncio.Lock()):
        pending["inbox"] = []
        # Could have been answered while we were waiting.
        if _pending_confirmations.get(phone) is pending:
            await _process_replies(phone, pending, sorted(inbox, key=lambda reply: reply[0]))


async def _process_replies(phone: str, pending: dict, replies: list[tuple[float, str]]) -> None:
    """Act on everything the patient wrote in one batch."""
    if _is_expired(pending):
        logger.info("Reply from %s came after visit %s started, ignored", phone, pending["visit_id"])
        _pending_confirmations.pop(phone, None)
        return

    texts = [text for written_at, text in replies if not _is_left_to_admin(pending, written_at)]
    if not texts:
        logger.info("Admin is talking to %s, %d replies left to them", phone, len(replies))
        return
    text = " / ".join(texts)
    digit = _classify_replies(texts)

    try:
        visit = await _fetch_unchanged_visit(pending)
    except Exception:
        logger.exception("Could not re-read visit %s, status left as is", pending["visit_id"])
        await _send_whatsapp(phone, _NOT_SAVED_TEXT)
        return

    if visit is None:
        logger.info(
            "Visit %s was changed in ClinicCards after the reminder, reply '%s' from %s not applied",
            pending["visit_id"], text, phone,
        )
        _pending_confirmations.pop(phone, None)
        if digit:
            await _send_whatsapp(phone, _ALREADY_CHANGED_TEXT)
        return

    if digit:
        status, answer = _REPLY_ACTIONS[digit]
        if not await _update_visit_status(pending, visit, status):
            # Keep `pending` so that the patient can simply answer again.
            await _send_whatsapp(phone, _NOT_SAVED_TEXT)
            return
        _pending_confirmations.pop(phone, None)
        await _send_whatsapp(phone, answer)
        return

    # Unrecognized reply: flag the visit for staff to call the patient. `pending` stays
    # active so that a clear 1/2/3 still works. Replace our previous flag, if any, and
    # don't downgrade a visit that staff have already confirmed.
    note = _UNRECOGNIZED_FLAG.sub("", visit.get("note") or "")
    flagged_note = f"{note} | [WhatsApp] Не распознан ответ пациента: '{text}'. Нужен звонок.".strip(" |")
    status = "CONFIRMED" if visit.get("status") == "CONFIRMED" else "NOT_CONFIRMED"
    await _update_visit_status(pending, visit, status, note=flagged_note)
    await _send_whatsapp(phone, _UNRECOGNIZED_TEXT)
