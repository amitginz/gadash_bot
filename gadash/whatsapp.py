"""WhatsApp Business Cloud API channel.

Unlike the Telegram bot's 12-step guided ConversationHandler flow, a worker
here just sends one message — typed or a voice note — describing the job,
which goes through the same Gemini extraction as Telegram's voice feature
(gadash/ai_extract.py). Only registration (company code → name → password)
and the confirm-before-save step are their own small states. See the
"Key design decision" section of the WhatsApp integration plan for why.

One shared WhatsApp Business number serves every tenant — a worker's
whatsapp_number resolves their tenant on its own (gadash/workers.py), the
same pattern already used for the Telegram bot's telegram_id.

send_text_message/download_media degrade to a logged no-op if the three
WHATSAPP_* env vars aren't set, same as the rest of this app does when
GOOGLE_CREDS/BOT_TOKEN are missing.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone

import requests
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert

from gadash import ai_extract, matching
from gadash.auth import get_tenant_id_by_slug
from gadash.db import delete_work_entry_by, known_names, last_work_entry_by, log_audit, recent_work_entries_by, update_work_entry_by
from gadash.models import VALID_TASKS, WorkEntry
from gadash.models_db import WhatsAppProcessedMessage, WhatsAppSession, db
from gadash.service import create_entry
from gadash.workers import (
    _get_worker_by_whatsapp_number, _link_worker_whatsapp,
    _load_workers, _verify_worker,
)

_logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v20.0"

# ── Webhook verification & delivery ─────────────────────────────────────────

def verify_webhook(mode: str, token: str, challenge: str) -> str | None:
    """Meta's one-time webhook subscription handshake (GET /webhook/whatsapp).
    Returns the challenge string to echo back on success, None on failure —
    the route turns that into a 200/403."""
    expected = os.environ.get("WHATSAPP_VERIFY_TOKEN")
    if mode == "subscribe" and expected and token == expected:
        return challenge
    return None


def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Meta signs every webhook POST with HMAC-SHA256 of the raw body, keyed
    by the app secret, in the X-Hub-Signature-256 header ("sha256=<hex>").
    Without this check anyone who finds the webhook URL can forge a message
    from any worker's phone number. Fails closed if the secret isn't set."""
    secret = os.environ.get("WHATSAPP_APP_SECRET")
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header[len("sha256="):])


def is_configured() -> bool:
    return bool(os.environ.get("WHATSAPP_PHONE_NUMBER_ID") and os.environ.get("WHATSAPP_ACCESS_TOKEN"))


# Cloud API limit for the body of an interactive (button) message.
_BUTTON_BODY_LIMIT = 1024


class Reply(str):
    """A reply text that may carry quick-reply buttons as (id, title) pairs, at
    most 3 with titles of up to 20 characters. Every button also has a typed
    equivalent in the text, so sending the text alone still works."""

    def __new__(cls, text: str, buttons: tuple = ()):
        reply = super().__new__(cls, text)
        reply.buttons = tuple(buttons)
        return reply


def _message_payloads(to: str, body: str) -> list:
    """What to try sending, best first: buttons if the reply has them and fits,
    then plain text."""
    base = {"messaging_product": "whatsapp", "to": to}
    payloads = [{**base, "type": "text", "text": {"body": str(body)}}]
    buttons = getattr(body, "buttons", ())
    if buttons and len(body) <= _BUTTON_BODY_LIMIT:
        payloads.insert(0, {**base, "type": "interactive", "interactive": {
            "type": "button",
            "body": {"text": str(body)},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t}}
                                   for i, t in buttons]},
        }})
    return payloads


def send_text_message(to: str, body: str):
    if not is_configured():
        _logger.warning("[WhatsApp] not configured — would have sent to %s: %s", to, body)
        return
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages"
    headers = {"Authorization": f"Bearer {os.environ['WHATSAPP_ACCESS_TOKEN']}"}
    for payload in _message_payloads(to, body):
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=10)
            resp.raise_for_status()
            return
        except Exception as e:
            _logger.error("[WhatsApp] send of %s message to %s failed: %s", payload["type"], to, e)


def download_media(media_id: str) -> bytes:
    """Meta's media API is two calls: resolve the media id to a short-lived
    URL, then download from it — both need the access token."""
    headers = {"Authorization": f"Bearer {os.environ['WHATSAPP_ACCESS_TOKEN']}"}
    meta = requests.get(f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}",
                         headers=headers, timeout=10)
    meta.raise_for_status()
    media = requests.get(meta.json()["url"], headers=headers, timeout=20)
    media.raise_for_status()
    return media.content


def parse_incoming(payload: dict) -> list:
    """Pulls {"phone", "text", "audio_id", "id"} out of a Meta webhook POST body —
    one entry per text/audio message or button press (which also has
    "button_id") found. Silently ignores delivery/read
    status-update payloads (no "messages" key) and other message types
    (images, locations, ...) this flow doesn't handle."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for msg in change.get("value", {}).get("messages", []):
                phone = msg.get("from")
                if not phone:
                    continue
                if msg.get("type") == "text":
                    out.append({"phone": phone, "text": msg.get("text", {}).get("body", ""),
                                "audio_id": None, "id": msg.get("id")})
                elif msg.get("type") == "interactive":
                    pressed = msg.get("interactive", {}).get("button_reply")
                    if pressed:
                        out.append({"phone": phone, "text": pressed.get("title", ""), "audio_id": None,
                                    "id": msg.get("id"), "button_id": pressed.get("id", "")})
                elif msg.get("type") == "audio":
                    out.append({"phone": phone, "text": None,
                                "audio_id": msg.get("audio", {}).get("id"), "id": msg.get("id")})
    return out


# WhatsApp Cloud API retries webhook delivery when it doesn't get a fast
# enough response (our handler calls out to Gemini and the Send API before
# returning) — the same message can arrive more than once, even at the same
# instant. Message ids (wamid) are recorded in Postgres rather than process
# memory so a retry landing after a restart or deploy is still caught, and the
# INSERT ... ON CONFLICT is atomic: two deliveries racing each other can't
# both conclude they were first.
DEDUP_RETENTION = timedelta(days=7)


def is_duplicate_message(message_id: str | None) -> bool:
    """Checks-and-marks: the first call for a given message id returns False
    and records it; every subsequent call (a Meta webhook retry) returns
    True. Callers should skip all processing — audio download included —
    for a duplicate, not just the save step."""
    if not message_id:
        return False
    inserted = db.session.execute(
        pg_insert(WhatsAppProcessedMessage).values(message_id=message_id).on_conflict_do_nothing()
    )
    db.session.execute(delete(WhatsAppProcessedMessage).where(
        WhatsAppProcessedMessage.created_at < datetime.now(timezone.utc) - DEDUP_RETENTION))
    db.session.commit()
    return inserted.rowcount == 0


# ── Conversation ─────────────────────────────────────────────────────────────

WELCOME_MESSAGE = (
    "שלום! 👋 כאן הבוט של מערכת גד\"ש לדיווח עבודות שדה.\n\n"
    "כדי להתחיל, שלח לי את קוד החברה שקיבלת מהמנהל שלך."
)

HELP_MESSAGE = (
    "ℹ️ *איך משתמשים בבוט*\n\n"
    "*דיווח:* שלח הודעה או הקלטה עם לקוח, עבודה, חלקה ושעות, למשל:\n"
    "_ריססתי אתמול אצל משה כהן בחלקה הצפונית 4 שעות_\n"
    "אפשר כמה עבודות בהודעה אחת. תאשר אותן אחת אחת.\n\n"
    "*לפני שמירה:* *כן* לשמירה, *לא* לביטול, או תיקון: *שנה שעות ל-5*.\n"
    "*אחרי שמירה:* *תקן אחרון* (או ישר *שנה שעות ל-5*) מתקן את הדיווח האחרון שלך, "
    "ו-*מחק אחרון* מוחק אותו.\n"
    "*היסטוריה:* *הדיווחים האחרונים שלי*."
)

_HELP_COMMANDS = {"עזרה", "help", "?"}
_RECENT_COMMANDS = {"הדיווחים האחרונים שלי", "הדיווחים שלי", "דיווחים אחרונים"}
RECENT_LIMIT = 5
MAX_JOBS = 5  # from one message

# Buttons that are safe to press at any time (deleting still asks first).
_COMMAND_BUTTONS = {"cmd:recent": "הדיווחים האחרונים שלי", "cmd:delete": "מחק אחרון",
                    "cmd:fix": "תקן אחרון"}
_AFTER_SAVE_BUTTONS = (("cmd:fix", "✏️ תקן אחרון"), ("cmd:recent", "📋 האחרונים שלי"),
                       ("cmd:delete", "🗑️ מחק אחרון"))
_FIX_LAST_COMMANDS = {"תקן אחרון", "תקן את האחרון", "שנה אחרון", "שנה את האחרון"}
_STALE_BUTTON_MESSAGE = "הכפתור הזה כבר לא בתוקף."


def _answer_buttons(session: dict, yes_title: str, no_title: str) -> tuple:
    """Yes/no buttons tied to the confirmation now pending, so that a button
    left higher up in the chat can't answer a later question."""
    token = session.setdefault("token", secrets.token_hex(4))
    return ((f"yes:{token}", yes_title), (f"no:{token}", no_title))

# (emoji, friendly label) per ai_extract field, for the pre-save summary —
# keeps the raw internal Hebrew keys off the screen and makes each line easy
# to scan on a phone. Falls back to a bullet + the raw key for anything new.
FIELD_DISPLAY = {
    "שם לקוח": ("👤", "לקוח"),
    "תאריך":   ("📅", "תאריך"),
    "עבודה":   ("🔧", "עבודה"),
    "שם חלקה": ("📍", "חלקה"),
    "גידול":   ("🌾", "גידול"),
    "כמות":    ("📏", "כמות"),
    "שעות":    ("⏱️", "שעות"),
    "כלי":     ("🚜", "כלי"),
    "מפעיל":   ("👷", "מפעיל"),
    "הערות":   ("📝", "הערות"),
}


# A conversation left half-finished is dropped after this long — otherwise a
# stray "כן" days later would save a report the worker had forgotten about.
SESSION_TTL = timedelta(minutes=30)


def _load_session(phone: str) -> dict | None:
    """The stored in-progress conversation for `phone`, or None."""
    row = db.session.get(WhatsAppSession, phone)
    if row is None:
        return None
    if datetime.now(timezone.utc) - row.updated_at > SESSION_TTL:
        db.session.delete(row)
        db.session.commit()
        return None
    return {"state": row.state, **row.data}


def _save_session(phone: str, session: dict) -> None:
    """Persist a conversation in progress; a finished one (IDLE) has no row —
    a registered worker with nothing pending is re-derived from the workers
    table on every message, so removing or changing a worker takes effect
    immediately instead of whenever the process next restarts."""
    row = db.session.get(WhatsAppSession, phone)
    if session["state"] == "IDLE":
        if row is not None:
            db.session.delete(row)
    else:
        data = {k: v for k, v in session.items() if k != "state"}
        if row is None:
            row = WhatsAppSession(phone=phone, state=session["state"], data=data)
            db.session.add(row)
        else:
            row.state, row.data = session["state"], data
        row.updated_at = datetime.now(timezone.utc)
    db.session.commit()


TRANSCRIBING_MESSAGE = "🎤 קיבלתי את ההקלטה, מפענח… זה יכול לקחת עד דקה."


def expects_report(phone: str) -> bool:
    """Whether a voice note from `phone` would be read as a new report: a
    registered worker with nothing pending, and the model configured."""
    return (ai_extract.is_available() and _load_session(phone) is None
            and _get_worker_by_whatsapp_number(phone) is not None)


def handle_message(phone: str, text: str | None, audio_bytes: bytes | None,
                   button_id: str | None = None) -> str:
    """Returns the reply for the caller to send back to `phone`. `button_id`
    is set when the message is a press on one of our buttons."""
    session = _load_session(phone)
    if button_id in _COMMAND_BUTTONS:
        text = _COMMAND_BUTTONS[button_id]
    elif button_id is not None:
        answer, token, label = (button_id.split(":", 2) + ["", ""])[:3]
        if answer not in ("yes", "no", "use") or session is None or session.get("token") != token:
            return _STALE_BUTTON_MESSAGE
        if answer == "use":
            if label not in session.get("suggest", {}):
                return _STALE_BUTTON_MESSAGE
            text = f"שנה {label} ל{session['suggest'][label]}"
        else:
            text = "כן" if answer == "yes" else "לא"
    if session is None:
        worker = _get_worker_by_whatsapp_number(phone)
        if not worker:
            _save_session(phone, {"state": "REGISTER_TENANT"})
            return WELCOME_MESSAGE
        session = {"state": "IDLE", "tenant_id": worker["tenant_id"], "worker_name": worker["שם"]}
    reply = _dispatch(phone, session, (text or "").strip(), audio_bytes)
    _save_session(phone, session)
    return reply


def _dispatch(phone: str, session: dict, text: str, audio_bytes: bytes | None) -> str:
    state = session["state"]
    if state == "REGISTER_TENANT":
        return _step_register_tenant(session, text)
    if state == "REGISTER_NAME":
        return _step_register_name(session, text)
    if state == "REGISTER_PASSWORD":
        return _step_register_password(phone, session, text)
    if _normalize_answer(text) in _HELP_COMMANDS:
        return HELP_MESSAGE  # any pending confirmation stays open
    if " ".join(text.rstrip(".!?").split()) in _RECENT_COMMANDS:
        return _recent_reports(session)  # likewise
    if state == "ASK_CLIENT":
        return _step_ask_client(session, text)
    if state == "CONFIRM":
        return _step_confirm(session, text)
    if state == "CONFIRM_DELETE":
        return _step_confirm_delete(session, text)
    if _is_delete_last_command(text):
        return _step_delete_last(session)
    if " ".join(text.rstrip(".!?").split()) in _FIX_LAST_COMMANDS:
        return _step_fix_last(session, text)
    if text.split()[:1] and text.split()[0] in _EDIT_VERBS:
        return _step_fix_last(session, text)  # nothing pending: about the saved one
    return _step_report(session, text, audio_bytes)


def _step_register_tenant(session: dict, text: str) -> str:
    tenant_id = get_tenant_id_by_slug(text)
    if not tenant_id:
        return "קוד חברה לא נמצא. בדוק עם המנהל ונסה שוב:"
    session["reg_tenant_id"] = tenant_id
    session["state"] = "REGISTER_NAME"
    return "מה שם המשתמש שלך (כפי שמופיע במערכת)?"


def _step_register_name(session: dict, text: str) -> str:
    tenant_id = session.get("reg_tenant_id")
    if not any(w["שם"] == text for w in _load_workers(tenant_id)):
        session.clear()
        session["state"] = "REGISTER_TENANT"
        return "שם לא נמצא במערכת. פנה למנהל, ואז שלח שוב את קוד החברה כדי לנסות מהתחלה."
    session["reg_name"] = text
    session["state"] = "REGISTER_PASSWORD"
    return "הכנס סיסמה:"


def _step_register_password(phone: str, session: dict, text: str) -> str:
    tenant_id = session.get("reg_tenant_id")
    name = session.get("reg_name", "")
    if tenant_id and _verify_worker(tenant_id, name, text):
        _link_worker_whatsapp(tenant_id, name, phone)
        session.clear()
        session.update(state="IDLE", tenant_id=tenant_id, worker_name=name)
        return f"✅ נרשמת בהצלחה כ-{name}!\nשלח לי הודעה או הקלטה עם פרטי עבודה כדי לדווח."
    session.clear()
    session["state"] = "REGISTER_TENANT"
    return "סיסמה שגויה. שלח שוב את קוד החברה כדי לנסות מהתחלה."


def _format_summary(fields: dict) -> str:
    """One icon + label line per non-empty field, in FIELD_DISPLAY order.
    Takes any dict keyed by the Hebrew field names; other keys are ignored."""
    return "\n".join(
        f"{emoji} *{label}:* {fields[key]}"
        for key, (emoji, label) in FIELD_DISPLAY.items() if fields.get(key)
    )


def _step_report(session: dict, text: str, audio_bytes: bytes | None) -> str:
    if not ai_extract.is_available():
        return "🎤 דיווח לא זמין כרגע. נסה שוב מאוחר יותר."
    try:
        if audio_bytes is not None:
            known = known_names(session["tenant_id"])
            clients, places = (sorted(known[key], key=known[key].get, reverse=True) for key in _NAME_KEYS)
            jobs = ai_extract.extract_jobs_from_audio(audio_bytes, clients=clients, fields=places)
        elif text:
            jobs = ai_extract.extract_jobs_from_text(text)
        else:
            return "שלח הודעה כתובה או הקלטה עם פרטי העבודה — לקוח, סוג עבודה, חלקה, שעות."
    except Exception as e:
        _logger.warning("[WhatsApp] extraction failed: %s", e)
        return "❌ לא הצלחתי לנתח את ההודעה. נסה שוב."

    jobs = [job for job in jobs if _describes_work(job)]
    if not jobs:
        return "לא זיהיתי שם לקוח בהודעה. נסה שוב ותזכיר את שם הלקוח."

    session["queue"] = jobs[:MAX_JOBS]
    session["job_total"] = len(session["queue"])
    notes = []
    if len(jobs) > 1:
        notes.append(f"📑 זיהיתי {len(jobs)} עבודות. נאשר אותן אחת אחת.")
    if len(jobs) > MAX_JOBS:
        notes.append(f"אפשר עד {MAX_JOBS} בהודעה אחת, שלח את השאר אחר כך.")
    return _next_job(session, "\n".join(notes))


def _describes_work(job: dict) -> bool:
    """Whether there is enough here to be worth asking about. A greeting comes
    back from the model as an empty job of type "אחר"."""
    return (bool(job["שם לקוח"]) or job["עבודה"] != "אחר"
            or any(job.get(k) for k in ("שם חלקה", "גידול", "כמות", "שעות")))


def _next_job(session: dict, before: str = "") -> Reply:
    """Put the next queued job up for confirmation, under `before`."""
    queue = session["queue"]
    fields = queue.pop(0)
    _use_existing_spelling(session["tenant_id"], fields, _NAME_KEYS)
    session["pending_fields"] = fields
    session["state"] = "CONFIRM"
    session.pop("token", None)  # the previous job's buttons must not answer this one
    total = session.get("job_total", 1)
    intro = f"{before}\n\n" if before else ""
    if total > 1:
        intro += f"*עבודה {total - len(queue)} מתוך {total}* (לביטול כל הנותרות: *בטל הכל*)\n\n"
    if not fields["שם לקוח"]:
        return _ask_client(session, intro)
    return _confirm_reply(session, _confirm_prompt(fields, intro=intro))


def _ask_client(session: dict, intro: str = "") -> Reply:
    """Keep what was understood and ask only for the missing client."""
    session["state"] = "ASK_CLIENT"
    cancel = _answer_buttons(session, "", "❌ בטל")[1]
    return Reply(
        f"{intro}{_format_summary(session['pending_fields'])}\n\n"
        "❓ *מי הלקוח?* כתוב את השם, או *לא* לביטול.",
        (cancel,),
    )


def _step_ask_client(session: dict, text: str) -> str:
    if _normalize_answer(text) == _CANCEL_ALL and session.get("queue"):
        return _cancel_all(session)
    if _is_no(text):
        session.pop("pending_fields", None)
        session["state"] = "IDLE"
        return _next_job(session, "בוטל.") if session.get("queue") else "בוטל."
    words = " ".join(text.rstrip(".!?").split())
    name = words.removeprefix("שנה לקוח ל").removeprefix("אצל ").strip()
    # A command, a "yes" or a whole sentence is not somebody's name.
    if (not name or len(name) > 40 or _is_yes(name) or _is_delete_last_command(words)
            or words in _FIX_LAST_COMMANDS or name.split()[0] in _EDIT_VERBS):
        return _ask_client(session, "כדי להמשיך אני צריך רק את שם הלקוח.\n\n")
    fields = session.pop("pending_fields")
    fields["שם לקוח"] = name
    session.setdefault("queue", []).insert(0, fields)
    return _next_job(session)


def _cancel_all(session: dict) -> str:
    count = len(session.pop("queue")) + 1
    session.pop("pending_fields", None)
    session["state"] = "IDLE"
    return f"בוטלו {count} העבודות שנותרו."


# Fields matched against existing names, with the word a worker types for each.
_NAME_KEYS = {"שם לקוח": "לקוח", "שם חלקה": "חלקה"}
_NAME_ICONS = {"שם לקוח": "👤", "שם חלקה": "📍"}


def _use_existing_spelling(tenant_id: int, fields: dict, keys) -> None:
    known = known_names(tenant_id)
    for key in keys:
        if fields.get(key):
            fields[key] = matching.canonical(fields[key], known[key], key == "שם חלקה")


def _confirm_reply(session: dict, text: str) -> Reply:
    """The reply while a report waits for כן/לא: save and cancel buttons, and,
    when a name is close to one that already exists, a question about it."""
    buttons = _answer_buttons(session, "✅ שמור", "❌ בטל")
    fields, known = session["pending_fields"], known_names(session["tenant_id"])
    session["suggest"] = {}
    for key, label in _NAME_KEYS.items():
        options = matching.similar(fields.get(key, ""), known[key], key == "שם חלקה")
        if not options:
            continue
        names = " או ".join(f"*{o}*" for o in options)
        text += f"\n\n❓ {label} *{fields[key]}* לא קיים עדיין. התכוונת ל{names}? שלח *שנה {label} ל{options[0]}*."
        if len(buttons) < 3:  # WhatsApp allows three
            session["suggest"][label] = options[0]
            title = f"{_NAME_ICONS[key]} {options[0]}"[:20]
            buttons += ((f"use:{session['token']}:{label}", title),)
    return Reply(text, buttons)


def _recent_reports(session: dict) -> str:
    entries = recent_work_entries_by(session["tenant_id"], session["worker_name"], RECENT_LIMIT)
    if not entries:
        return "עדיין אין לך דיווחים."
    lines = []
    for e in entries:
        day = "/".join(reversed(e["תאריך"].split("-")))
        parts = [day, e["שם לקוח"], e["עבודה"], e["שם חלקה"],
                 f"{e['שעות']} שעות" if e["שעות"] else ""]
        lines.append("• " + " | ".join(p for p in parts if p))
    return "📋 *הדיווחים האחרונים שלך:*\n\n" + "\n".join(lines)


def _confirm_prompt(fields: dict, intro: str = "") -> str:
    return (
        f"{intro}📋 בדוק שהפרטים נכונים:\n\n{_format_summary(fields)}\n\n"
        "משהו לא נכון? שלח *שנה* ושדה, למשל: *שנה שעות ל-5* או *שנה עבודה לדישון*.\n"
        "הכל תקין? שלח *כן* לשמירה, או *לא* לביטול."
    )


# ── Natural-language yes / no ────────────────────────────────────────────────

_YES = {"כן", "אישור", "מאשר", "ok", "okay", "yes", "y", "👍"}
_NO = {"לא", "ביטול", "בטל", "no", "n", "👎"}
_CANCEL_ALL = "בטל הכל"


def _normalize_answer(text: str) -> str:
    """Lower-cased, with surrounding space/punctuation and emoji skin-tone or
    variation modifiers removed, so "כן.", " Yes! " and 👍🏽 all compare equal
    to their plain forms."""
    text = re.sub("[\U0001F3FB-\U0001F3FF\uFE0F]", "", text.strip().lower())
    return text.strip(" .!,")


def _is_yes(text: str) -> bool:
    return _normalize_answer(text) in _YES


def _is_no(text: str) -> bool:
    return _normalize_answer(text) in _NO


# ── Correcting a pending report ──────────────────────────────────────────────

_FIELD_BY_LABEL = {label: key for key, (_, label) in FIELD_DISPLAY.items()}
_EDIT_VERBS = {"שנה", "תקן"}


def _parse_date(text: str) -> str | None:
    text = text.strip()
    today = date.today()
    if text == "היום":
        return today.isoformat()
    if text == "אתמול":
        return (today - timedelta(days=1)).isoformat()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})", text)  # day/month
    if m:
        # Reports are of work already done: the latest such day that has passed.
        for year in (today.year, today.year - 1):
            try:
                parsed = date(year, int(m[2]), int(m[1]))
            except ValueError:
                continue
            if parsed <= today:
                return parsed.isoformat()
    return None


def _clean_edit_value(raw: str) -> str:
    """"שנה שעות ל-5" / "לדישון" / ": 5" -> the bare value. In "שנה X ל…" the
    ל is the Hebrew "to", so exactly one leading ל is dropped (a name that
    itself starts with ל is written with it doubled: "ללוי")."""
    value = raw.strip()
    if value.startswith("ל"):
        value = value[1:]
    return value.lstrip(":=-־ ").strip()


def _validated_edit(key: str, value: str) -> tuple[str | None, str | None]:
    """(normalised value, None) or (None, error message)."""
    if key == "עבודה":
        task = ai_extract.match_task(value)
        if task is None:
            return None, "סוג עבודה לא מוכר. האפשרויות: " + ", ".join(sorted(VALID_TASKS)) + "."
        return task, None
    if key == "שעות":
        try:
            hours = float(value.replace(",", "."))
        except ValueError:
            hours = float("nan")
        if not math.isfinite(hours) or hours <= 0:
            return None, "שעות צריכות להיות מספר גדול מ-0, למשל: *שנה שעות ל-5*."
        return (str(int(hours)) if hours.is_integer() else str(hours)), None
    if key == "תאריך":
        parsed = _parse_date(value)
        if parsed is None:
            return None, "לא הבנתי את התאריך. אפשר: 2026-10-19, 19/10/2026, היום או אתמול."
        if parsed > date.today().isoformat():
            return None, "אי אפשר לדווח על תאריך עתידי. בדוק את התאריך ושלח שוב."
        return parsed, None
    return value, None


# Where one message holds several edits: before another "שנה"/"תקן" that follows
# a comma, a new line or "ו". A comma inside a value (a note, say) stays put.
_NEXT_EDIT = re.compile(r"(?:\s*[,;\n]\s*ו?|\s+ו)(?=(?:שנה|תקן)\s)")


def _step_edit(session: dict, text: str) -> str | None:
    """Apply one or more "שנה <שדה> ל<ערך>" corrections to the pending report,
    all of them or — if any is unreadable — none. None if `text` isn't an edit
    command at all."""
    fields = dict(session["pending_fields"])
    for part in _NEXT_EDIT.split(text.strip()):
        tokens = part.split()
        if not tokens or tokens[0] not in _EDIT_VERBS:
            return None
        error = _apply_edit(fields, tokens)
        if error:
            return error
    # Only names just typed: a saved entry being fixed keeps its other spellings.
    changed = [k for k in _NAME_KEYS if fields.get(k) != session["pending_fields"].get(k)]
    _use_existing_spelling(session["tenant_id"], fields, changed)
    session["pending_fields"] = fields
    return _confirm_prompt(fields, intro="✏️ עודכן.\n\n")


def _apply_edit(fields: dict, tokens: list) -> str | None:
    """Apply one correction to `fields`. Returns an error message, or None."""
    rest = tokens[1:]
    if len(rest) > 1 and rest[0] == "שם":  # "שנה שם לקוח ל…"
        rest = rest[1:]
    # "שנה ל-7 שעות": the new value first and the field last.
    if (len(rest) > 1 and rest[0] not in _FIELD_BY_LABEL and rest[0].startswith("ל")
            and rest[-1] in _FIELD_BY_LABEL):
        rest = [rest[-1], *rest[:-1]]
    label, raw_value = (rest[0].rstrip(":") if rest else ""), " ".join(rest[1:])  # "שעות: 7"
    key = _FIELD_BY_LABEL.get(label)
    if key is None:
        return ("לא הבנתי איזה שדה לשנות. השדות: " + ", ".join(_FIELD_BY_LABEL) +
                ".\nלמשל: *שנה שעות ל-5*")
    value = _clean_edit_value(raw_value)
    if not value:
        return f"חסר ערך חדש ל{label}. למשל: *שנה {label} ל…*"
    new_value, error = _validated_edit(key, value)
    if error:
        return error
    fields[key] = new_value
    return None


def _step_confirm(session: dict, text: str) -> str:
    fields = session.get("pending_fields", {})
    if _normalize_answer(text) == _CANCEL_ALL and session.get("queue"):
        return _cancel_all(session)
    if _is_yes(text):
        tenant_id, worker_name = session["tenant_id"], session["worker_name"]
        session.pop("pending_fields", None)
        row_id = session.pop("edit_row_id", None)
        original = session.pop("edit_original", None)
        session["state"] = "IDLE"
        if row_id is not None:
            if fields == original:
                return "לא היה שינוי, הרשומה נשארה כמו שהייתה."
            return _save_fix(tenant_id, row_id, worker_name, fields)
        try:
            entry = WorkEntry.from_bot(fields, worker_name)
            create_entry(tenant_id, entry, worker_name)
        except ValueError as e:
            result = f"❌ שגיאת אימות: {e}"
        except Exception as e:
            result = f"❌ שגיאה בשמירה: {e}"
        else:
            if session.get("queue"):
                return _next_job(session, "✅ נשמר.")
            return Reply("✅ נשמר בהצלחה!\nטעית? שלח *מחק אחרון*.", _AFTER_SAVE_BUTTONS)
        return _next_job(session, result) if session.get("queue") else result
    if _is_no(text):
        session.pop("pending_fields", None)
        session["state"] = "IDLE"
        if session.pop("edit_row_id", None) is not None:
            return "בוטל. הרשומה נשארה כמו שהייתה."
        if session.get("queue"):
            return _next_job(session, "בוטל.")
        return "בוטל."
    edited = _step_edit(session, text)
    if edited is not None:
        # A successful edit replaces the pending dict; an error leaves it.
        changed = session["pending_fields"] is not fields
        return _confirm_reply(session, edited) if changed else edited
    return _confirm_reply(session, "שלח *כן* לשמירה, *לא* לביטול, או *שנה* ושדה לתיקון.")


def _step_fix_last(session: dict, text: str) -> str:
    """Reopen the worker's own most recent entry for correction. `text` is
    either a "fix the last one" command or already a "שנה <שדה> ל<ערך>" edit.
    Nothing changes in the database until the worker confirms."""
    last = last_work_entry_by(session["tenant_id"], session["worker_name"])
    if last is None:
        return "אין לך רשומות לתקן."
    session["pending_fields"] = {key: last[key] for key in FIELD_DISPLAY}
    session["edit_original"] = dict(session["pending_fields"])
    session["edit_row_id"] = last["_row_id"]
    session["state"] = "CONFIRM"
    session.pop("token", None)
    if " ".join(text.rstrip(".!?").split()) in _FIX_LAST_COMMANDS:
        return _confirm_reply(session, (
            f"✏️ הדיווח האחרון שלך:\n\n{_format_summary(last)}\n\n"
            "מה לתקן? למשל: *שנה שעות ל-5*.\nבסיום שלח *כן* לשמירה, או *לא* לביטול."))
    before = dict(session["pending_fields"])
    reply = _step_edit(session, text)
    if session["pending_fields"] != before:
        return _confirm_reply(session, "✏️ תיקון לדיווח האחרון שלך, עוד לא נשמר.\n\n"
                                       + reply.removeprefix("✏️ עודכן.\n\n"))
    return _confirm_reply(session, f"{reply}\n\nלביטול התיקון שלח *לא*.")


def _save_fix(tenant_id: int, row_id: int, worker_name: str, fields: dict) -> str:
    try:
        entry = WorkEntry.from_bot(fields, worker_name)
        if not update_work_entry_by(tenant_id, row_id, worker_name, entry):
            return "הרשומה כבר לא קיימת."
    except ValueError as e:
        return f"❌ שגיאת אימות: {e}"
    except Exception as e:
        return f"❌ שגיאה בשמירה: {e}"
    log_audit(tenant_id, "edit", worker_name, f"row {row_id}: {entry.client} | {entry.date}")
    return Reply("✅ הרשומה עודכנה.", _AFTER_SAVE_BUTTONS)


_DELETE_LAST_COMMANDS = {"מחק אחרון", "מחק את האחרון"}


def _is_delete_last_command(text: str) -> bool:
    return " ".join(text.rstrip(".!?").split()) in _DELETE_LAST_COMMANDS


def _step_delete_last(session: dict) -> str:
    """Offer to delete the worker's own most recent entry — never anyone
    else's, which is what Telegram's /undo does (it removes the tenant's last
    row). Asks first, since this is the one destructive command."""
    last = last_work_entry_by(session["tenant_id"], session["worker_name"])
    if last is None:
        return "אין לך רשומות למחיקה."
    session["delete_row_id"] = last["_row_id"]
    session["delete_detail"] = f"{last['שם לקוח']} | {last['תאריך']} | {last['עבודה']}"
    session["state"] = "CONFIRM_DELETE"
    session.pop("token", None)
    return Reply(
        f"🗑️ למחוק את הרשומה האחרונה שלך?\n\n{_format_summary(last)}\n\n"
        "שלח *כן* למחיקה או *לא* לביטול.",
        _answer_buttons(session, "🗑️ מחק", "השאר"),
    )


def _step_confirm_delete(session: dict, text: str) -> str:
    if _is_yes(text):
        tenant_id, worker_name = session["tenant_id"], session["worker_name"]
        row_id = session.pop("delete_row_id", None)
        detail = session.pop("delete_detail", "")
        session["state"] = "IDLE"
        if row_id is None or not delete_work_entry_by(tenant_id, row_id, worker_name):
            return "הרשומה כבר לא קיימת."
        log_audit(tenant_id, "undo", worker_name, detail)
        return f"✅ הרשומה נמחקה:\n{detail}"
    if _is_no(text):
        session.pop("delete_row_id", None)
        session.pop("delete_detail", None)
        session["state"] = "IDLE"
        return "בוטל. הרשומה נשארה."
    return Reply("שלח *כן* למחיקה או *לא* לביטול.", _answer_buttons(session, "🗑️ מחק", "השאר"))
