"""Tests for gadash/whatsapp.py.

Nothing here hits the real WhatsApp Cloud API or Gemini — requests.post/get
and gadash.ai_extract's Gemini client are mocked, same approach already used
for the Telegram voice feature's tests. The conversation logic itself
(registration, free-text/voice job reporting, confirm) runs for real against
a local Postgres, same as every other test this session.
"""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from gadash import whatsapp
from gadash.models import WorkEntry
from gadash.models_db import WhatsAppProcessedMessage, WhatsAppSession, db


def _fake_gemini(monkeypatch, fields: dict):
    """Make the extraction step return `fields` without calling Gemini."""
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    response = MagicMock()
    response.text = json.dumps(fields)
    model = MagicMock()
    model.generate_content.return_value = response
    genai = MagicMock()
    genai.GenerativeModel.return_value = model
    monkeypatch.setattr("gadash.ai_extract._genai", genai)


def _state(phone: str) -> str:
    """Conversation state as stored in Postgres. A worker with nothing pending
    has no row at all, which reads as IDLE."""
    session = whatsapp._load_session(phone)
    return session["state"] if session else "IDLE"


class TestVerifyWebhook:

    def test_correct_mode_and_token_returns_challenge(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "secret123")
        assert whatsapp.verify_webhook("subscribe", "secret123", "chal-abc") == "chal-abc"

    def test_wrong_token_returns_none(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "secret123")
        assert whatsapp.verify_webhook("subscribe", "wrong", "chal-abc") is None

    def test_wrong_mode_returns_none(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "secret123")
        assert whatsapp.verify_webhook("unsubscribe", "secret123", "chal-abc") is None

    def test_no_verify_token_configured_returns_none(self, monkeypatch):
        monkeypatch.delenv("WHATSAPP_VERIFY_TOKEN", raising=False)
        assert whatsapp.verify_webhook("subscribe", "anything", "chal-abc") is None


class TestParseIncoming:

    def test_text_message(self):
        payload = {"entry": [{"changes": [{"value": {"messages": [
            {"from": "972501234567", "type": "text", "text": {"body": "שלום"}, "id": "wamid.1"}
        ]}}]}]}
        assert whatsapp.parse_incoming(payload) == [
            {"phone": "972501234567", "text": "שלום", "audio_id": None, "id": "wamid.1"}
        ]

    def test_audio_message(self):
        payload = {"entry": [{"changes": [{"value": {"messages": [
            {"from": "972501234567", "type": "audio", "audio": {"id": "media-42"}, "id": "wamid.2"}
        ]}}]}]}
        assert whatsapp.parse_incoming(payload) == [
            {"phone": "972501234567", "text": None, "audio_id": "media-42", "id": "wamid.2"}
        ]

    def test_status_update_payload_yields_nothing(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.abc", "status": "delivered"}]}}]}]}
        assert whatsapp.parse_incoming(payload) == []

    def test_unsupported_message_type_skipped(self):
        payload = {"entry": [{"changes": [{"value": {"messages": [
            {"from": "972501234567", "type": "image", "image": {"id": "img-1"}}
        ]}}]}]}
        assert whatsapp.parse_incoming(payload) == []

    def test_empty_payload(self):
        assert whatsapp.parse_incoming({}) == []


class TestSendTextMessage:

    def test_not_configured_skips_send(self, monkeypatch):
        monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
        monkeypatch.delenv("WHATSAPP_ACCESS_TOKEN", raising=False)
        called = MagicMock()
        monkeypatch.setattr("gadash.whatsapp.requests.post", called)
        whatsapp.send_text_message("972501234567", "hi")
        called.assert_not_called()

    def test_configured_posts_to_graph_api(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "pnid-1")
        monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "tok-1")
        fake_resp = MagicMock()
        fake_post = MagicMock(return_value=fake_resp)
        monkeypatch.setattr("gadash.whatsapp.requests.post", fake_post)

        whatsapp.send_text_message("972501234567", "שלום")

        fake_post.assert_called_once()
        url, kwargs = fake_post.call_args[0][0], fake_post.call_args[1]
        assert "pnid-1/messages" in url
        assert kwargs["json"]["to"] == "972501234567"
        assert kwargs["json"]["text"]["body"] == "שלום"
        assert kwargs["headers"]["Authorization"] == "Bearer tok-1"
        fake_resp.raise_for_status.assert_called_once()


class TestDownloadMedia:

    def test_resolves_url_then_downloads(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "tok-1")
        meta_resp = MagicMock()
        meta_resp.json.return_value = {"url": "https://graph.example/media-file"}
        file_resp = MagicMock()
        file_resp.content = b"fake-audio-bytes"

        fake_get = MagicMock(side_effect=[meta_resp, file_resp])
        monkeypatch.setattr("gadash.whatsapp.requests.get", fake_get)

        result = whatsapp.download_media("media-42")

        assert result == b"fake-audio-bytes"
        assert fake_get.call_count == 2
        assert "media-42" in fake_get.call_args_list[0][0][0]
        assert fake_get.call_args_list[1][0][0] == "https://graph.example/media-file"


class TestRegistrationFlow:

    def test_first_ever_message_gets_welcome_and_is_not_treated_as_slug(self, mock_gsheet):
        """A brand-new phone number's first message — whatever it says —
        should get the welcome/instructions, not be silently interpreted
        as a (probably wrong) company-code guess."""
        reply = whatsapp.handle_message("972509999999", "Hi", None)
        assert reply == whatsapp.WELCOME_MESSAGE
        assert _state("972509999999") == "REGISTER_TENANT"

    def test_registers_and_links_worker(self, mock_gsheet):
        from gadash import auth
        from gadash.workers import _add_worker, _get_worker_by_whatsapp_number

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        slug = auth.get_tenant_slug(mock_gsheet.tenant_id)
        phone = "972501234567"

        r0 = whatsapp.handle_message(phone, "שלום", None)
        assert r0 == whatsapp.WELCOME_MESSAGE

        r1 = whatsapp.handle_message(phone, slug, None)
        assert "שם המשתמש" in r1

        r2 = whatsapp.handle_message(phone, "דני", None)
        assert "סיסמה" in r2

        r3 = whatsapp.handle_message(phone, "pw12345", None)
        assert "נרשמת בהצלחה" in r3
        assert _get_worker_by_whatsapp_number(phone) == {"שם": "דני", "tenant_id": mock_gsheet.tenant_id}

    def test_wrong_slug_stays_on_step(self, mock_gsheet):
        phone = "972500000001"
        whatsapp.handle_message(phone, "היי", None)  # consumes the welcome step
        reply = whatsapp.handle_message(phone, "no-such-slug", None)
        assert "לא נמצא" in reply
        assert _state(phone) == "REGISTER_TENANT"

    def test_wrong_name_resets_to_tenant_step(self, mock_gsheet):
        from gadash import auth
        slug = auth.get_tenant_slug(mock_gsheet.tenant_id)
        phone = "972500000002"
        whatsapp.handle_message(phone, "היי", None)  # consumes the welcome step
        whatsapp.handle_message(phone, slug, None)
        reply = whatsapp.handle_message(phone, "לא קיים בכלל", None)
        assert "לא נמצא" in reply
        assert _state(phone) == "REGISTER_TENANT"

    def test_wrong_password_resets_to_tenant_step(self, mock_gsheet):
        from gadash import auth
        from gadash.workers import _add_worker
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        slug = auth.get_tenant_slug(mock_gsheet.tenant_id)
        phone = "972500000003"
        whatsapp.handle_message(phone, "היי", None)  # consumes the welcome step
        whatsapp.handle_message(phone, slug, None)
        whatsapp.handle_message(phone, "דני", None)
        reply = whatsapp.handle_message(phone, "wrong-password", None)
        assert "שגויה" in reply
        assert _state(phone) == "REGISTER_TENANT"

    def test_already_linked_worker_skips_registration_after_restart(self, mock_gsheet, monkeypatch):
        """A worker already linked in the DB has no conversation row and no
        process memory to rely on — the very next message should resolve
        straight to the report flow, not ask them to register again."""
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000004")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

        assert whatsapp._load_session("972500000004") is None
        reply = whatsapp.handle_message("972500000004", "עבדתי היום", None)

        assert "לא זמין" in reply  # the report-flow's fallback, not a registration prompt
        assert _state("972500000004") == "IDLE"


class TestJobReportFlow:

    def test_text_report_flows_to_confirm_and_saves(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000010")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        fake_response = MagicMock()
        fake_response.text = json.dumps({
            "שם לקוח": "איתמר", "עבודה": "ריסוס", "שעות": "3",
            "תאריך": "", "שם חלקה": "", "גידול": "", "כמות": "", "כלי": "", "מפעיל": "", "הערות": "",
        })
        fake_model = MagicMock()
        fake_model.generate_content.return_value = fake_response
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = fake_model
        monkeypatch.setattr("gadash.ai_extract._genai", fake_genai)

        r1 = whatsapp.handle_message("972500000010", "עבדתי אצל איתמר, ריססתי 3 שעות", None)
        assert "איתמר" in r1
        assert "👤 *לקוח:* איתמר" in r1
        assert "🔧 *עבודה:* ריסוס" in r1
        assert _state("972500000010") == "CONFIRM"

        r2 = whatsapp.handle_message("972500000010", "כן", None)
        assert "נשמר" in r2
        assert "מחק אחרון" in r2  # tells the worker how to undo a mistake
        assert _state("972500000010") == "IDLE"

        df = load_work_entries(mock_gsheet.tenant_id)
        assert len(df) == 1
        assert df.iloc[0]["שם לקוח"] == "איתמר"
        assert df.iloc[0]["מזין"] == "דני"

    def test_confirm_no_cancels_without_saving(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000011")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        fake_response = MagicMock()
        fake_response.text = json.dumps({"שם לקוח": "מאי", "עבודה": "חריש"})
        fake_model = MagicMock()
        fake_model.generate_content.return_value = fake_response
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = fake_model
        monkeypatch.setattr("gadash.ai_extract._genai", fake_genai)

        whatsapp.handle_message("972500000011", "עבדתי אצל מאי חריש", None)
        reply = whatsapp.handle_message("972500000011", "לא", None)

        assert "בוטל" in reply
        assert load_work_entries(mock_gsheet.tenant_id).empty

    def test_voice_report_uses_audio_extraction(self, mock_gsheet, monkeypatch):
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000012")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        fake_response = MagicMock()
        fake_response.text = json.dumps({"שם לקוח": "יורי", "עבודה": "קציר"})
        fake_model = MagicMock()
        fake_model.generate_content.return_value = fake_response
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = fake_model
        monkeypatch.setattr("gadash.ai_extract._genai", fake_genai)

        reply = whatsapp.handle_message("972500000012", None, b"fake-audio-bytes")
        assert "יורי" in reply
        blob = fake_model.generate_content.call_args[0][0][0]
        assert blob["data"] == b"fake-audio-bytes"

    def test_no_client_name_stays_idle(self, mock_gsheet, monkeypatch):
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000013")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        fake_response = MagicMock()
        fake_response.text = json.dumps({"שם לקוח": "", "עבודה": "חריש"})
        fake_model = MagicMock()
        fake_model.generate_content.return_value = fake_response
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = fake_model
        monkeypatch.setattr("gadash.ai_extract._genai", fake_genai)

        reply = whatsapp.handle_message("972500000013", "עבדתי היום", None)
        assert "לקוח" in reply
        assert _state("972500000013") == "IDLE"

    def test_gemini_unavailable_gives_clear_message(self, mock_gsheet, monkeypatch):
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000014")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

        reply = whatsapp.handle_message("972500000014", "עבדתי אצל מישהו", None)
        assert "לא זמין" in reply


class TestDuplicateMessages:
    """Meta retries webhook delivery when it doesn't get a fast response —
    the same message id can arrive more than once. Found in production
    testing: a slow reply (Gemini + Send API round trip) caused the same
    'כן' confirm to be redelivered and saved 3 times before this existed."""

    def test_first_call_is_not_a_duplicate(self):
        assert whatsapp.is_duplicate_message("wamid.abc") is False

    def test_second_call_with_same_id_is_a_duplicate(self):
        assert whatsapp.is_duplicate_message("wamid.abc") is False
        assert whatsapp.is_duplicate_message("wamid.abc") is True
        assert whatsapp.is_duplicate_message("wamid.abc") is True

    def test_different_ids_are_independent(self):
        assert whatsapp.is_duplicate_message("wamid.1") is False
        assert whatsapp.is_duplicate_message("wamid.2") is False
        assert whatsapp.is_duplicate_message("wamid.1") is True
        assert whatsapp.is_duplicate_message("wamid.2") is True

    def test_missing_id_is_never_flagged_as_duplicate(self):
        assert whatsapp.is_duplicate_message(None) is False
        assert whatsapp.is_duplicate_message(None) is False

    def test_first_sighting_is_recorded_in_the_database(self):
        assert whatsapp.is_duplicate_message("wamid.persisted") is False
        assert db.session.get(WhatsAppProcessedMessage, "wamid.persisted") is not None

    def test_records_past_retention_are_purged(self):
        old = datetime.now(timezone.utc) - whatsapp.DEDUP_RETENTION - timedelta(hours=1)
        db.session.add(WhatsAppProcessedMessage(message_id="wamid.ancient", created_at=old))
        db.session.commit()

        assert whatsapp.is_duplicate_message("wamid.fresh") is False  # triggers the purge
        assert db.session.get(WhatsAppProcessedMessage, "wamid.ancient") is None
        assert whatsapp.is_duplicate_message("wamid.ancient") is False  # forgotten, so treated as new

    def test_retried_confirm_does_not_double_save(self, mock_gsheet, monkeypatch):
        """End-to-end shape of the bug: the same 'כן' webhook delivered twice
        must save the work entry once, not twice."""
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp

        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000020")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        fake_response = MagicMock()
        fake_response.text = json.dumps({"שם לקוח": "רותם", "עבודה": "דיסוק"})
        fake_model = MagicMock()
        fake_model.generate_content.return_value = fake_response
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = fake_model
        monkeypatch.setattr("gadash.ai_extract._genai", fake_genai)

        whatsapp.handle_message("972500000020", "עבדתי אצל רותם דיסוק", None)

        # Simulate app.py's route: check is_duplicate_message before calling
        # handle_message at all, exactly like the real webhook loop does.
        confirm_id = "wamid.confirm-1"
        assert whatsapp.is_duplicate_message(confirm_id) is False
        whatsapp.handle_message("972500000020", "כן", None)

        # Meta retries delivery of the same confirm event.
        assert whatsapp.is_duplicate_message(confirm_id) is True
        # A real caller would skip calling handle_message entirely here.

        df = load_work_entries(mock_gsheet.tenant_id)
        assert len(df) == 1


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TestVerifySignature:

    def test_valid_signature_accepted(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        body = b'{"entry": []}'
        assert whatsapp.verify_signature(body, _sign(body, "s3cret")) is True

    def test_tampered_body_rejected(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        sig = _sign(b'{"entry": []}', "s3cret")
        assert whatsapp.verify_signature(b'{"entry": [1]}', sig) is False

    def test_wrong_secret_rejected(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        body = b"{}"
        assert whatsapp.verify_signature(body, _sign(body, "other")) is False

    def test_missing_or_malformed_header_rejected(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        body = b"{}"
        digest = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        assert whatsapp.verify_signature(body, None) is False
        assert whatsapp.verify_signature(body, "") is False
        assert whatsapp.verify_signature(body, digest) is False  # no "sha256=" prefix

    def test_fails_closed_when_secret_not_configured(self, monkeypatch):
        monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)
        body = b"{}"
        assert whatsapp.verify_signature(body, _sign(body, "")) is False
        assert whatsapp.verify_signature(body, _sign(body, "anything")) is False


class TestWebhookRouteSignature:
    """The POST route must not process (or reply to) anything unsigned —
    otherwise anyone who finds the URL can forge a worker's message."""

    def _post(self, body: bytes, signature: str | None):
        import app as app_module
        headers = {"X-Hub-Signature-256": signature} if signature else {}
        return app_module.app.test_client().post(
            "/webhook/whatsapp", data=body, content_type="application/json", headers=headers)

    def _payload(self) -> bytes:
        return json.dumps({"entry": [{"changes": [{"value": {"messages": [
            {"from": "972500000099", "type": "text", "text": {"body": "היי"}, "id": "wamid.route-1"}
        ]}}]}]}).encode()

    @pytest.fixture
    def spies(self, monkeypatch):
        handle, send = MagicMock(return_value="reply"), MagicMock()
        monkeypatch.setattr(whatsapp, "handle_message", handle)
        monkeypatch.setattr(whatsapp, "send_text_message", send)
        return handle, send

    def test_unsigned_request_rejected_and_not_processed(self, mock_gsheet, monkeypatch, spies):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        resp = self._post(self._payload(), None)
        assert resp.status_code == 403
        spies[0].assert_not_called()
        spies[1].assert_not_called()

    def test_forged_signature_rejected_and_not_processed(self, mock_gsheet, monkeypatch, spies):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        body = self._payload()
        resp = self._post(body, _sign(body, "attacker-guess"))
        assert resp.status_code == 403
        spies[0].assert_not_called()

    def test_rejected_when_secret_not_configured(self, mock_gsheet, monkeypatch, spies):
        monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)
        body = self._payload()
        resp = self._post(body, _sign(body, ""))
        assert resp.status_code == 403
        spies[0].assert_not_called()

    def test_signed_request_is_processed_and_replied_to(self, mock_gsheet, monkeypatch, spies):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        body = self._payload()
        resp = self._post(body, _sign(body, "s3cret"))
        assert resp.status_code == 200
        spies[0].assert_called_once_with("972500000099", "היי", None, None)
        spies[1].assert_called_once_with("972500000099", "reply")


class TestPersistentConversations:
    """Conversation state lives in Postgres, not process memory: it survives
    restarts, and every message re-derives a registered worker from the
    workers table instead of trusting a cached copy."""

    def test_registration_progress_is_stored_then_cleared(self, mock_gsheet):
        from gadash import auth
        from gadash.workers import _add_worker
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        slug = auth.get_tenant_slug(mock_gsheet.tenant_id)
        phone = "972500000030"

        whatsapp.handle_message(phone, "היי", None)
        whatsapp.handle_message(phone, slug, None)
        row = db.session.get(WhatsAppSession, phone)
        assert row.state == "REGISTER_NAME"
        assert row.data == {"reg_tenant_id": mock_gsheet.tenant_id}

        whatsapp.handle_message(phone, "דני", None)
        whatsapp.handle_message(phone, "pw12345", None)
        assert db.session.get(WhatsAppSession, phone) is None  # registered: nothing pending

    def test_pending_report_is_stored_and_saved_on_confirm(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000031")
        _fake_gemini(monkeypatch, {"שם לקוח": "גל", "עבודה": "גיזום", "שעות": "2"})

        whatsapp.handle_message("972500000031", "גזמתי אצל גל שעתיים", None)
        row = db.session.get(WhatsAppSession, "972500000031")
        assert row.state == "CONFIRM"
        assert row.data["pending_fields"]["שם לקוח"] == "גל"
        assert row.data["worker_name"] == "דני"

        assert "נשמר" in whatsapp.handle_message("972500000031", "כן", None)
        assert db.session.get(WhatsAppSession, "972500000031") is None
        assert len(load_work_entries(mock_gsheet.tenant_id)) == 1

    def test_stale_confirmation_expires_instead_of_saving(self, mock_gsheet, monkeypatch):
        """A forgotten pending report must not be saved by a stray "כן" later."""
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000032")
        _fake_gemini(monkeypatch, {"שם לקוח": "גל", "עבודה": "גיזום"})
        whatsapp.handle_message("972500000032", "גזמתי אצל גל", None)

        row = db.session.get(WhatsAppSession, "972500000032")
        row.updated_at = datetime.now(timezone.utc) - whatsapp.SESSION_TTL - timedelta(minutes=1)
        db.session.commit()
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

        reply = whatsapp.handle_message("972500000032", "כן", None)
        assert "נשמר" not in reply
        assert load_work_entries(mock_gsheet.tenant_id).empty
        assert db.session.get(WhatsAppSession, "972500000032") is None

    def test_removed_worker_cannot_keep_reporting(self, mock_gsheet, monkeypatch):
        """Used to keep working until the process restarted, via a cached
        in-memory session."""
        from gadash.workers import _add_worker, _delete_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000033")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        assert "לא זמין" in whatsapp.handle_message("972500000033", "עבדתי", None)  # recognized

        _delete_worker(mock_gsheet.tenant_id, "דני")
        assert whatsapp.handle_message("972500000033", "עבדתי", None) == whatsapp.WELCOME_MESSAGE


class TestDeleteLast:
    """"מחק אחרון": a worker removes their own most recent entry, after
    confirming. Telegram's equivalent deletes the tenant's last row whoever
    entered it — this must never do that."""

    PHONE = "972500000040"

    def _worker(self, tenant_id, name="דני", phone=PHONE):
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(tenant_id, name, "pw12345")
        _link_worker_whatsapp(tenant_id, name, phone)

    def _entry(self, tenant_id, client, by):
        from gadash.db import append_work_entry
        append_work_entry(tenant_id, WorkEntry(client=client, date="2026-10-20", task="חריש",
                                               hours="3", entered_by=by))

    def _clients(self, tenant_id):
        from gadash.db import load_work_entries
        return list(load_work_entries(tenant_id)["שם לקוח"])

    def test_nothing_to_delete(self, mock_gsheet):
        self._worker(mock_gsheet.tenant_id)
        self._entry(mock_gsheet.tenant_id, "של אורי", "אורי")
        assert "אין לך רשומות" in whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        assert _state(self.PHONE) == "IDLE"

    def test_deletes_only_own_last_entry_and_only_after_confirming(self, mock_gsheet):
        from gadash.db import read_audit_log
        t = mock_gsheet.tenant_id
        self._worker(t)
        self._entry(t, "ראשון", "דני")
        self._entry(t, "אחרון-של-דני", "דני")
        self._entry(t, "של-אורי", "אורי")  # newest in the tenant, but not his

        ask = whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        assert "אחרון-של-דני" in ask and "של-אורי" not in ask
        assert _state(self.PHONE) == "CONFIRM_DELETE"
        assert len(self._clients(t)) == 3  # nothing deleted yet

        done = whatsapp.handle_message(self.PHONE, "כן", None)
        assert "נמחקה" in done and "אחרון-של-דני" in done
        assert self._clients(t) == ["ראשון", "של-אורי"]
        assert _state(self.PHONE) == "IDLE"
        assert any(e["action"] == "undo" and e["user"] == "דני" for e in read_audit_log(t))

    def test_declining_keeps_the_entry(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._worker(t)
        self._entry(t, "x", "דני")
        whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        assert "נשארה" in whatsapp.handle_message(self.PHONE, "לא", None)
        assert self._clients(t) == ["x"]
        assert _state(self.PHONE) == "IDLE"

    def test_unclear_answer_keeps_waiting(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._worker(t)
        self._entry(t, "x", "דני")
        whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        assert "כן" in whatsapp.handle_message(self.PHONE, "אולי", None)
        assert _state(self.PHONE) == "CONFIRM_DELETE"
        assert self._clients(t) == ["x"]

    @pytest.mark.parametrize("command", ["מחק אחרון.", "  מחק   אחרון ", "מחק את האחרון!", "מחק את האחרון"])
    def test_command_wording_variants(self, mock_gsheet, command):
        t = mock_gsheet.tenant_id
        self._worker(t)
        self._entry(t, "x", "דני")
        assert "למחוק" in whatsapp.handle_message(self.PHONE, command, None)
        assert _state(self.PHONE) == "CONFIRM_DELETE"

    def test_entry_already_gone_by_confirmation_time(self, mock_gsheet):
        from gadash.db import delete_work_entry, load_work_entries
        t = mock_gsheet.tenant_id
        self._worker(t)
        self._entry(t, "x", "דני")
        whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        delete_work_entry(t, int(load_work_entries(t).iloc[0]["_row_id"]))  # e.g. removed on the website
        assert "כבר לא קיימת" in whatsapp.handle_message(self.PHONE, "כן", None)

    def test_a_same_named_worker_in_another_tenant_is_untouched(self, mock_gsheet):
        from gadash import auth
        t = mock_gsheet.tenant_id
        other = auth.create_tenant("חווה אחרת", "othermgr-x1", "pw123456", slug="other-farm-x1")
        self._worker(t)
        self._entry(t, "אצלנו", "דני")
        self._entry(other, "אצלם", "דני")
        whatsapp.handle_message(self.PHONE, "מחק אחרון", None)
        whatsapp.handle_message(self.PHONE, "כן", None)
        assert self._clients(t) == []
        assert self._clients(other) == ["אצלם"]


PENDING = {"שם לקוח": "גל", "תאריך": "2026-10-20", "עבודה": "חריש", "שעות": "3"}


def _start_pending_report(mock_gsheet, monkeypatch, phone="972500000050"):
    """A linked worker whose report is waiting for כן/לא."""
    from gadash.workers import _add_worker, _link_worker_whatsapp
    _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
    _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", phone)
    _fake_gemini(monkeypatch, PENDING)
    whatsapp.handle_message(phone, "דיווח", None)
    assert _state(phone) == "CONFIRM"
    return phone


def _pending_fields(phone):
    return whatsapp._load_session(phone)["pending_fields"]


class TestNaturalYesNo:

    @pytest.mark.parametrize("text", ["כן", "כן.", " כן  ", "אישור", "מאשר", "OK", "Yes!", "y", "👍", "👍🏽", "👍️"])
    def test_yes_variants(self, text):
        assert whatsapp._is_yes(text) is True
        assert whatsapp._is_no(text) is False

    @pytest.mark.parametrize("text", ["לא", "לא.", "ביטול", "בטל", "No", "n", "👎", "👎🏿"])
    def test_no_variants(self, text):
        assert whatsapp._is_no(text) is True
        assert whatsapp._is_yes(text) is False

    @pytest.mark.parametrize("text", ["אולי", "כן אבל", "כן כן", "", "😀", "לא יודע"])
    def test_anything_else_is_neither(self, text):
        assert whatsapp._is_yes(text) is False
        assert whatsapp._is_no(text) is False

    @pytest.mark.parametrize("text", ["כן.", "אישור", "👍", "👍🏽", "OK", "Yes!"])
    def test_any_yes_saves_the_report(self, mock_gsheet, monkeypatch, text):
        from gadash.db import load_work_entries
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        assert "נשמר" in whatsapp.handle_message(phone, text, None)
        assert len(load_work_entries(mock_gsheet.tenant_id)) == 1

    @pytest.mark.parametrize("text", ["לא.", "ביטול", "👎", "No"])
    def test_any_no_cancels_the_report(self, mock_gsheet, monkeypatch, text):
        from gadash.db import load_work_entries
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        assert "בוטל" in whatsapp.handle_message(phone, text, None)
        assert load_work_entries(mock_gsheet.tenant_id).empty
        assert _state(phone) == "IDLE"

    def test_yes_variant_also_confirms_a_deletion(self, mock_gsheet):
        from gadash.db import append_work_entry, load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp
        t = mock_gsheet.tenant_id
        _add_worker(t, "דני", "pw12345")
        _link_worker_whatsapp(t, "דני", "972500000051")
        append_work_entry(t, WorkEntry(client="x", date="2026-10-20", task="חריש", entered_by="דני"))
        whatsapp.handle_message("972500000051", "מחק אחרון", None)
        assert "נמחקה" in whatsapp.handle_message("972500000051", "אישור", None)
        assert load_work_entries(t).empty


class TestEditBeforeSaving:
    """"שנה <שדה> ל<ערך>" fixes one field of the pending report, so a worker
    doesn't have to re-send the whole message when only the hours or the task
    type came out wrong."""

    @pytest.mark.parametrize("command, key, expected", [
        ("שנה שעות ל-5",              "שעות",   "5"),
        ("שנה שעות 5.5",              "שעות",   "5.5"),
        ("שנה שעות: 7",               "שעות",   "7"),
        ("שנה שעות ל5,5",             "שעות",   "5.5"),
        ("שנה שעות ל-5.0",            "שעות",   "5"),
        ("תקן עבודה לדישון",          "עבודה",  "דישון"),
        ("שנה עבודה ל-בציר",          "עבודה",  "בציר"),
        ("שנה עבודה ריסוס חומרים",    "עבודה",  "ריסוס"),
        ("שנה לקוח לדני",             "שם לקוח", "דני"),
        ("שנה שם לקוח לדני",          "שם לקוח", "דני"),
        ("שנה לקוח ללוי",             "שם לקוח", "לוי"),
        ("שנה חלקה לחלקה ב",          "שם חלקה", "חלקה ב"),
        ("שנה גידול לחיטה",           "גידול",  "חיטה"),
        ("שנה הערות ל-הגיע מאוחר",    "הערות",  "הגיע מאוחר"),
        ("שנה תאריך ל-2026-10-19",    "תאריך",  "2026-10-19"),
        ("שנה תאריך ל19/10/2026",     "תאריך",  "2026-10-19"),
        ("שנה תאריך ל19.10.2026",     "תאריך",  "2026-10-19"),
    ])
    def test_valid_edit_updates_that_field_only(self, mock_gsheet, monkeypatch, command, key, expected):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        before = dict(_pending_fields(phone))
        reply = whatsapp.handle_message(phone, command, None)

        assert "עודכן" in reply and expected in reply
        after = _pending_fields(phone)
        assert after[key] == expected
        assert {k: v for k, v in after.items() if k != key} == {k: v for k, v in before.items() if k != key}
        assert _state(phone) == "CONFIRM"  # still waiting for כן/לא

    def test_relative_dates(self, mock_gsheet, monkeypatch):
        from datetime import date as d
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        whatsapp.handle_message(phone, "שנה תאריך לאתמול", None)
        assert _pending_fields(phone)["תאריך"] == (d.today() - timedelta(days=1)).isoformat()
        whatsapp.handle_message(phone, "שנה תאריך להיום", None)
        assert _pending_fields(phone)["תאריך"] == d.today().isoformat()

    @pytest.mark.parametrize("command, expected_in_reply", [
        ("שנה שעות לכמה",          "מספר גדול מ-0"),
        ("שנה שעות ל-0",           "מספר גדול מ-0"),
        ("שנה שעות ל-nan",         "מספר גדול מ-0"),
        ("שנה שעות ל-1e999",       "מספר גדול מ-0"),
        ("שנה עבודה לשחייה",       "האפשרויות"),
        ("שנה תאריך ל-2026-13-45", "לא הבנתי את התאריך"),
        ("שנה תאריך ל31/02",       "לא הבנתי את התאריך"),
        ("שנה פרח ל-5",            "לא הבנתי איזה שדה"),
        ("שנה",                    "לא הבנתי איזה שדה"),
        ("תקן את זה",              "לא הבנתי איזה שדה"),
        ("שנה לקוח",               "חסר ערך"),
        ("שנה לקוח ל",             "חסר ערך"),
    ])
    def test_invalid_edit_is_explained_and_changes_nothing(self, mock_gsheet, monkeypatch, command, expected_in_reply):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        before = dict(_pending_fields(phone))
        reply = whatsapp.handle_message(phone, command, None)
        assert expected_in_reply in reply
        assert _pending_fields(phone) == before
        assert _state(phone) == "CONFIRM"

    def test_words_that_merely_start_like_the_verb_are_not_edits(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        before = dict(_pending_fields(phone))
        reply = whatsapp.handle_message(phone, "שנהב אצל גל", None)
        assert "לתיקון" in reply  # the generic reprompt, not an edit attempt
        assert _pending_fields(phone) == before

    def test_edits_accumulate_and_the_corrected_report_is_what_gets_saved(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        whatsapp.handle_message(phone, "שנה שעות ל-5", None)
        whatsapp.handle_message(phone, "שנה עבודה לדישון", None)
        assert "נשמר" in whatsapp.handle_message(phone, "כן", None)

        row = load_work_entries(mock_gsheet.tenant_id).iloc[0]
        assert (row["שם לקוח"], row["עבודה"], row["שעות"], row["תאריך"]) == ("גל", "דישון", "5", "2026-10-20")

    def test_an_edit_refreshes_the_session_expiry(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        row = db.session.get(WhatsAppSession, phone)
        row.updated_at = datetime.now(timezone.utc) - whatsapp.SESSION_TTL + timedelta(minutes=1)  # about to expire
        db.session.commit()
        whatsapp.handle_message(phone, "שנה שעות ל-5", None)
        assert datetime.now(timezone.utc) - db.session.get(WhatsAppSession, phone).updated_at < timedelta(minutes=1)

    def test_the_prompt_teaches_the_edit_command(self, mock_gsheet, monkeypatch):
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000052")
        _fake_gemini(monkeypatch, PENDING)
        prompt = whatsapp.handle_message("972500000052", "דיווח", None)
        assert "שנה שעות ל-5" in prompt and "שנה עבודה לדישון" in prompt


class TestWebhookRouteMessages:
    """What the route itself does with a signed delivery: the parts around
    handle_message that the conversation tests above don't go through."""

    PHONE = "972500000060"

    @pytest.fixture
    def sent(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", "s3cret")
        replies = []
        monkeypatch.setattr("gadash.whatsapp.send_text_message",
                            lambda phone, text: replies.append((phone, text)))
        return replies

    def _post(self, *messages):
        body = json.dumps({"entry": [{"changes": [{"value": {"messages": list(messages)}}]}]}).encode()
        # Meta has no login session, so not the logged-in `client` fixture.
        import app as app_module
        return app_module.app.test_client().post("/webhook/whatsapp", data=body, content_type="application/json",
                           headers={"X-Hub-Signature-256": _sign(body, "s3cret")})

    def _text(self, body, message_id):
        return {"from": self.PHONE, "id": message_id, "type": "text", "text": {"body": body}}

    def _voice(self, message_id):
        return {"from": self.PHONE, "id": message_id, "type": "audio", "audio": {"id": "media-1"}}

    def test_same_message_twice_in_one_delivery_is_answered_once(self, mock_gsheet, sent):
        message = self._text("היי", "wamid.twice")
        assert self._post(message, message).status_code == 200
        assert len(sent) == 1

    def test_unsupported_message_is_acknowledged_without_a_reply(self, mock_gsheet, sent):
        image = {"from": self.PHONE, "id": "wamid.img", "type": "image", "image": {"id": "i"}}
        assert self._post(image).status_code == 200
        assert sent == []

    def test_failed_voice_download_tells_the_worker(self, mock_gsheet, sent, monkeypatch):
        monkeypatch.setattr("gadash.whatsapp.download_media",
                            MagicMock(side_effect=RuntimeError("boom")))
        assert self._post(self._voice("wamid.voice")).status_code == 200
        assert len(sent) == 1
        assert "לא הצלחתי להוריד" in sent[0][1]


class TestExtractionFailure:

    @pytest.mark.parametrize("failure", [
        RuntimeError("quota exceeded"),
        ValueError("model did not return JSON"),
    ])
    def test_worker_is_asked_to_retry_and_nothing_is_left_pending(self, mock_gsheet, monkeypatch, failure):
        from gadash.db import load_work_entries
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", "972500000061")
        monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
        monkeypatch.setattr("gadash.ai_extract.extract_fields_from_text", MagicMock(side_effect=failure))

        reply = whatsapp.handle_message("972500000061", "ריססתי אצל משה", None)

        assert "נסה שוב" in reply
        assert _state("972500000061") == "IDLE"
        assert load_work_entries(mock_gsheet.tenant_id).empty


class TestEditedDateIsNeverInTheFuture:

    @pytest.mark.parametrize("value, expected", [
        ("20.12", "2026-12-20"),
        ("26.12", "2026-12-26"),  # today
        ("28.12", "2025-12-28"),  # not reached yet this year
        ("29.2", None),           # no 29 February in either year
    ])
    def test_day_and_month_mean_the_latest_one_that_has_passed(self, monkeypatch, value, expected):
        from datetime import date

        class FrozenDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 12, 26)

        monkeypatch.setattr(whatsapp, "date", FrozenDate)
        assert whatsapp._parse_date(value) == expected

    def test_explicit_future_date_is_refused_and_changes_nothing(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        reply = whatsapp.handle_message(phone, "שנה תאריך ל-2099-01-01", None)
        assert "עתידי" in reply
        assert _pending_fields(phone)["תאריך"] == PENDING["תאריך"]


class TestHelp:

    PHONE = "972500000070"

    def _worker(self, tenant_id):
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(tenant_id, "דני", self.PHONE)

    @pytest.mark.parametrize("command", ["עזרה", "help", "?", " עזרה. "])
    def test_help_is_answered_without_calling_the_model(self, mock_gsheet, monkeypatch, command):
        self._worker(mock_gsheet.tenant_id)
        extract = MagicMock()
        monkeypatch.setattr("gadash.ai_extract.extract_fields_from_text", extract)
        assert whatsapp.handle_message(self.PHONE, command, None) == whatsapp.HELP_MESSAGE
        extract.assert_not_called()

    def test_help_keeps_the_pending_report_open(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        assert whatsapp.handle_message(phone, "עזרה", None) == whatsapp.HELP_MESSAGE
        assert _state(phone) == "CONFIRM"
        assert _pending_fields(phone)["שם לקוח"] == PENDING["שם לקוח"]


def _yes_no(reply):
    (yes, _), (no, _) = reply.buttons
    return yes, no


class TestButtons:

    def test_confirmation_offers_save_and_cancel_within_whatsapp_limits(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        reply = whatsapp.handle_message(phone, "אולי", None)
        assert [t for _, t in reply.buttons] == ["✅ שמור", "❌ בטל"]
        assert all(len(t) <= 20 for _, t in reply.buttons)

    def test_save_button_saves(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        yes, _ = _yes_no(whatsapp.handle_message(phone, "שנה שעות ל-5", None))
        reply = whatsapp.handle_message(phone, "✅ שמור", None, yes)
        assert "נשמר" in reply
        assert [i for i, _ in reply.buttons] == ["cmd:fix", "cmd:recent", "cmd:delete"]
        assert list(load_work_entries(mock_gsheet.tenant_id)["שעות"]) == ["5"]

    def test_old_save_button_cannot_confirm_a_later_deletion(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        old_yes, _ = _yes_no(whatsapp.handle_message(phone, "אולי", None))
        whatsapp.handle_message(phone, "כן", None)
        whatsapp.handle_message(phone, "מחק אחרון", None)

        assert "לא בתוקף" in whatsapp.handle_message(phone, "✅ שמור", None, old_yes)
        assert _state(phone) == "CONFIRM_DELETE"
        assert len(load_work_entries(mock_gsheet.tenant_id)) == 1

    def test_button_with_nothing_pending_is_not_read_as_a_report(self, mock_gsheet, monkeypatch):
        extract = MagicMock()
        monkeypatch.setattr("gadash.ai_extract.extract_fields_from_text", extract)
        assert "לא בתוקף" in whatsapp.handle_message("972500000080", "✅ שמור", None, "yes:abcd")
        assert whatsapp._load_session("972500000080") is None
        extract.assert_not_called()

    def test_button_press_is_parsed_from_the_webhook(self):
        payload = {"entry": [{"changes": [{"value": {"messages": [
            {"from": "972501234567", "id": "wamid.b", "type": "interactive",
             "interactive": {"type": "button_reply", "button_reply": {"id": "yes:ab", "title": "✅ שמור"}}}
        ]}}]}]}
        assert whatsapp.parse_incoming(payload) == [
            {"phone": "972501234567", "text": "✅ שמור", "audio_id": None,
             "id": "wamid.b", "button_id": "yes:ab"}
        ]

    @pytest.mark.parametrize("status, expected_types", [
        (None,                  ["interactive"]),
        (RuntimeError("400"),   ["interactive", "text"]),
    ])
    def test_falls_back_to_plain_text_if_buttons_are_rejected(self, monkeypatch, status, expected_types):
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "pnid")
        monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "tok")
        first = MagicMock()
        first.raise_for_status.side_effect = status
        post = MagicMock(side_effect=[first, MagicMock()])
        monkeypatch.setattr("gadash.whatsapp.requests.post", post)

        whatsapp.send_text_message("972501234567", whatsapp.Reply("שלום", (("cmd:recent", "א"),)))

        assert [c.kwargs["json"]["type"] for c in post.call_args_list] == expected_types

    def test_a_reply_too_long_for_buttons_goes_as_text(self):
        long = whatsapp.Reply("א" * 1025, (("cmd:recent", "א"),))
        assert [p["type"] for p in whatsapp._message_payloads("1", long)] == ["text"]


class TestRecentReports:

    PHONE = "972500000081"

    def _worker(self, tenant_id):
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(tenant_id, "דני", self.PHONE)

    def _entry(self, tenant_id, client, by):
        from gadash.db import append_work_entry
        append_work_entry(tenant_id, WorkEntry(client=client, date="2026-10-20", task="חריש",
                                               hours="3", entered_by=by))

    def test_shows_own_last_five_newest_first(self, mock_gsheet):
        self._worker(mock_gsheet.tenant_id)
        for n in range(1, 8):
            self._entry(mock_gsheet.tenant_id, f"לקוח{n}", "דני")
        self._entry(mock_gsheet.tenant_id, "של-אורי", "אורי")

        reply = whatsapp.handle_message(self.PHONE, "הדיווחים האחרונים שלי", None)

        assert [n for n in range(1, 8) if f"לקוח{n} " in reply] == [3, 4, 5, 6, 7]
        assert reply.index("לקוח7") < reply.index("לקוח3")
        assert "של-אורי" not in reply
        assert "20/10/2026" in reply

    def test_no_entries_yet(self, mock_gsheet):
        self._worker(mock_gsheet.tenant_id)
        assert "אין לך דיווחים" in whatsapp.handle_message(self.PHONE, "x", None, "cmd:recent")

    def test_keeps_a_pending_report_open(self, mock_gsheet, monkeypatch):
        phone = _start_pending_report(mock_gsheet, monkeypatch)
        whatsapp.handle_message(phone, "הדיווחים שלי", None)
        assert _state(phone) == "CONFIRM"


class TestFixSavedEntry:

    PHONE = "972500000090"

    def _setup(self, tenant_id):
        from gadash.db import append_work_entry
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(tenant_id, "דני", self.PHONE)
        for client, by in [("ראשון", "דני"), ("אחרון-של-דני", "דני"), ("של-אורי", "אורי")]:
            append_work_entry(tenant_id, WorkEntry(client=client, date="2026-10-20", task="חריש",
                                                   hours="3", tool="טרקטור", entered_by=by))

    def _rows(self, tenant_id):
        from gadash.db import load_work_entries
        df = load_work_entries(tenant_id)
        return list(zip(df["שם לקוח"], df["שעות"], df["כלי"], df["מזין"]))

    def _say(self, text, button=None):
        return whatsapp.handle_message(self.PHONE, text, None, button)

    def test_edit_command_changes_own_last_entry_only_after_confirming(self, mock_gsheet, monkeypatch):
        from gadash.db import read_audit_log
        t = mock_gsheet.tenant_id
        self._setup(t)
        extract = MagicMock()
        monkeypatch.setattr("gadash.ai_extract.extract_fields_from_text", extract)
        before = self._rows(t)

        reply = self._say("שנה שעות ל-7")
        assert "אחרון-של-דני" in reply and "עוד לא נשמר" in reply
        assert self._rows(t) == before

        assert "עודכנה" in self._say("כן")
        assert self._rows(t) == [before[0], ("אחרון-של-דני", "7", "טרקטור", "דני"), before[2]]
        assert _state(self.PHONE) == "IDLE"
        assert any(e["action"] == "edit" and e["user"] == "דני" for e in read_audit_log(t))
        extract.assert_not_called()

    def test_button_opens_the_entry_and_several_fields_can_be_changed(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._setup(t)
        assert "מה לתקן" in self._say("✏️ תקן אחרון", "cmd:fix")
        self._say("שנה לקוח לאבי")
        yes, _ = _yes_no(self._say("שנה שעות ל-5"))
        self._say("✅ שמור", yes)
        assert self._rows(t)[1] == ("אבי", "5", "טרקטור", "דני")
        assert len(self._rows(t)) == 3

    def test_declining_leaves_the_entry_as_it_was(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._setup(t)
        before = self._rows(t)
        self._say("שנה שעות ל-7")
        assert "נשארה כמו שהייתה" in self._say("לא")
        assert self._rows(t) == before

    @pytest.mark.parametrize("command", ["שנה ל7 שעות", "שנה ל-7 שעות", "תקן ל 7 שעות"])
    def test_value_before_field(self, mock_gsheet, command):
        t = mock_gsheet.tenant_id
        self._setup(t)
        self._say(command)
        self._say("כן")
        assert self._rows(t)[1][1] == "7"

    @pytest.mark.parametrize("command", [
        "שנה לקוח לאבי, שנה שעות ל-7", "שנה לקוח לאבי ושנה שעות ל-7",
        "שנה לקוח לאבי\nתקן שעות ל-7", "שנה לקוח לאבי, ושנה שעות ל-7",
    ])
    def test_several_edits_in_one_message(self, mock_gsheet, command):
        t = mock_gsheet.tenant_id
        self._setup(t)
        self._say(command)
        self._say("כן")
        assert self._rows(t)[1][:2] == ("אבי", "7")

    def test_one_bad_edit_in_a_message_changes_nothing(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._setup(t)
        assert "מספר גדול" in self._say("שנה לקוח לאבי, שנה שעות ל-אפס")
        assert "לא היה שינוי" in self._say("כן")
        assert self._rows(t)[1][:2] == ("אחרון-של-דני", "3")

    def test_a_comma_inside_a_value_is_kept(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._setup(t)
        assert "בוצי, רטוב" in self._say("שנה הערות לבוצי, רטוב")

    def test_unreadable_edit_explains_and_waits(self, mock_gsheet):
        t = mock_gsheet.tenant_id
        self._setup(t)
        reply = self._say("שנה משהו")
        assert "איזה שדה" in reply
        assert _state(self.PHONE) == "CONFIRM"

    def test_entry_deleted_in_the_meantime(self, mock_gsheet):
        from gadash.db import delete_work_entry, load_work_entries
        t = mock_gsheet.tenant_id
        self._setup(t)
        self._say("שנה שעות ל-7")
        delete_work_entry(t, int(load_work_entries(t).iloc[1]["_row_id"]))
        assert "כבר לא קיימת" in self._say("כן")
        assert len(self._rows(t)) == 2

    def test_nothing_to_fix(self, mock_gsheet):
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(mock_gsheet.tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(mock_gsheet.tenant_id, "דני", self.PHONE)
        assert "אין לך רשומות" in self._say("תקן אחרון")
        assert _state(self.PHONE) == "IDLE"
