"""WhatsApp messages are answered to Meta at once and handled afterwards."""
import threading
from unittest.mock import MagicMock

import app as app_module
from gadash import whatsapp
from gadash.background import OrderedByKey

PHONE = "972500000098"


def _done(queue):
    queue._pool.shutdown(wait=True)


def test_one_senders_jobs_run_in_order_and_others_are_not_held_up():
    queue, seen = OrderedByKey(), []
    release, other_ran = threading.Event(), threading.Event()
    queue.submit("a", lambda: (release.wait(5), seen.append("a1")))
    queue.submit("a", lambda: seen.append("a2"))
    queue.submit("b", lambda: (seen.append("b"), other_ran.set()))

    assert other_ran.wait(5)
    assert seen == ["b"]
    release.set()
    _done(queue)
    assert seen == ["b", "a1", "a2"]


def test_a_failing_job_does_not_block_the_next():
    queue, seen = OrderedByKey(), []
    queue.submit("a", lambda: 1 / 0)
    queue.submit("a", lambda: seen.append("next"))
    _done(queue)
    assert seen == ["next"]
    assert queue._waiting == {}


def _message(audio_id=None, text="עזרה", message_id="wamid.bg"):
    return {"phone": PHONE, "text": None if audio_id else text, "audio_id": audio_id, "id": message_id}


def _post(monkeypatch, message):
    monkeypatch.setattr(whatsapp, "verify_signature", lambda *a: True)
    monkeypatch.setattr(whatsapp, "parse_incoming", lambda payload: [message])
    return app_module.app.test_client().post("/webhook/whatsapp", json={})


def test_the_webhook_answers_before_the_message_is_handled(monkeypatch):
    queue, release, sent = OrderedByKey(), threading.Event(), []
    monkeypatch.setitem(app_module.app.config, "WHATSAPP_INLINE", False)
    monkeypatch.setattr(app_module, "_whatsapp_jobs", queue)
    monkeypatch.setattr(whatsapp, "send_text_message", lambda phone, body: sent.append(body))
    monkeypatch.setattr(whatsapp, "handle_message", lambda *a: (release.wait(5), "תשובה")[1])

    assert _post(monkeypatch, _message()).status_code == 200
    assert sent == []

    release.set()
    _done(queue)
    assert sent == ["תשובה"]


def _worker(tenant_id):
    from gadash.workers import _add_worker, _link_worker_whatsapp
    _add_worker(tenant_id, "דני", "pw12345")
    _link_worker_whatsapp(tenant_id, "דני", PHONE)


def _voice_note(monkeypatch):
    sent = []
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setattr("gadash.ai_extract._genai", MagicMock())
    monkeypatch.setattr(whatsapp, "send_text_message", lambda phone, body: sent.append(body))
    monkeypatch.setattr(whatsapp, "download_media", lambda media_id: b"ogg")
    monkeypatch.setattr(whatsapp, "handle_message", lambda *a: "תשובה")
    _post(monkeypatch, _message(audio_id="m1"))
    return sent


def test_a_report_by_voice_is_acknowledged_first(mock_gsheet, monkeypatch):
    _worker(mock_gsheet.tenant_id)
    assert _voice_note(monkeypatch) == [whatsapp.TRANSCRIBING_MESSAGE, "תשובה"]


def test_no_acknowledgement_when_the_voice_note_will_not_be_read(monkeypatch):
    assert _voice_note(monkeypatch) == ["תשובה"]  # not a registered worker


def test_an_unexpected_failure_is_reported_to_the_worker(monkeypatch):
    sent = []
    monkeypatch.setattr(whatsapp, "send_text_message", lambda phone, body: sent.append(body))
    monkeypatch.setattr(whatsapp, "handle_message", MagicMock(side_effect=RuntimeError("boom")))
    assert _post(monkeypatch, _message()).status_code == 200
    assert sent == ["❌ משהו השתבש. נסה שוב."]
