"""Pure-logic tests for gadash/ai_extract.py — the Gemini extraction shared
by the Telegram voice feature and the WhatsApp channel. No live Gemini call
here; these test the JSON-parsing/normalization logic against canned model
output, which is what actually determines correctness regardless of which
channel (voice audio or typed text) produced the input.
"""
import json
from datetime import date

import pytest

from gadash import ai_extract
from gadash.ai_extract import _fields_from_json, _normalize_task, _strip_json_fences


def test_strip_json_fences_removes_markdown_wrapper():
    assert _strip_json_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _strip_json_fences('{"a": 1}') == '{"a": 1}'


def test_normalize_task_exact_match():
    assert _normalize_task("קציר") == "קציר"


def test_normalize_task_fuzzy_match():
    assert _normalize_task("עשינו חריש היום") == "חריש"


def test_normalize_task_unrecognized_falls_back_to_other():
    assert _normalize_task("משהו מוזר לגמרי") == "אחר"
    assert _normalize_task("") == "אחר"


def test_fields_from_json_happy_path():
    raw = json.dumps({
        "שם לקוח": "איתמר", "תאריך": "2026-06-01", "עבודה": "ריסוס",
        "שם חלקה": "חלקה ב", "גידול": "חיטה", "כמות": "30 דונם",
        "שעות": "3.5", "כלי": "מרסס", "מפעיל": "דני", "הערות": "",
    })
    fields = _fields_from_json(raw)
    assert fields["שם לקוח"] == "איתמר"
    assert fields["עבודה"] == "ריסוס"
    assert fields["תאריך"] == "2026-06-01"


def test_fields_from_json_defaults_missing_date_to_today():
    from datetime import date
    raw = json.dumps({"שם לקוח": "רוזה", "עבודה": "קציר"})
    fields = _fields_from_json(raw)
    assert fields["תאריך"] == date.today().strftime("%Y-%m-%d")


def test_fields_from_json_strips_code_fences():
    raw = '```json\n{"שם לקוח": "מאי", "עבודה": "דיסוק"}\n```'
    fields = _fields_from_json(raw)
    assert fields["שם לקוח"] == "מאי"
    assert fields["עבודה"] == "דיסוק"


def test_fields_from_json_malformed_raises():
    with pytest.raises(json.JSONDecodeError):
        _fields_from_json("not json at all")


def test_is_available_false_without_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    from gadash import ai_extract
    assert ai_extract.is_available() is False


def test_is_available_true_with_api_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    from gadash import ai_extract
    assert ai_extract.is_available() is True


def test_match_task_returns_none_instead_of_defaulting_to_other():
    assert ai_extract.match_task("ריסוס") == "ריסוס"
    assert ai_extract.match_task("ריסוס חומרי הדברה") == "ריסוס"
    assert ai_extract.match_task("שחייה") is None
    assert ai_extract.match_task("") is None
    assert ai_extract._normalize_task("שחייה") == "אחר"  # the lenient sibling still defaults


@pytest.mark.parametrize("text, expected", [
    ("ריסוס חומרי הדברה", "ריסוס"),
    ("הדברה ואז ריסוס", "הדברה"),
    ("קציר ואחר כך דיסוק", "קציר"),
])
def test_match_task_picks_the_task_named_first(text, expected):
    assert ai_extract.match_task(text) == expected


def _freeze_today(monkeypatch, year, month, day):
    class FrozenDate(date):
        @classmethod
        def today(cls):
            return cls(year, month, day)

    monkeypatch.setattr(ai_extract, "date", FrozenDate)


@pytest.mark.parametrize("day, weekday", [
    (20, "ראשון"), (21, "שני"), (22, "שלישי"), (23, "רביעי"),
    (24, "חמישי"), (25, "שישי"), (26, "שבת"),
])
def test_prompt_states_today_and_its_hebrew_weekday(monkeypatch, day, weekday):
    _freeze_today(monkeypatch, 2026, 12, day)
    assert f"היום יום {weekday}, 2026-12-{day}." in ai_extract._prompt()


def _capture_gemini_call(monkeypatch):
    calls = []

    def fake_call(parts, model_name):
        calls.append((parts, model_name))
        return '{"שם לקוח": "משה"}'

    monkeypatch.setattr(ai_extract, "_call_gemini", fake_call)
    return calls


def test_typed_report_uses_the_text_model_and_carries_todays_date(monkeypatch):
    _freeze_today(monkeypatch, 2026, 12, 25)
    calls = _capture_gemini_call(monkeypatch)
    ai_extract.extract_fields_from_text("ריססתי אתמול אצל משה")
    (parts, model), = calls
    assert model == ai_extract.TEXT_MODEL
    assert "2026-12-25" in parts[0]
    assert parts[0].endswith("ריססתי אתמול אצל משה")


def test_voice_report_uses_the_audio_model_and_carries_todays_date(monkeypatch):
    _freeze_today(monkeypatch, 2026, 12, 25)
    calls = _capture_gemini_call(monkeypatch)
    ai_extract.extract_fields_from_audio(b"ogg-bytes")
    (parts, model), = calls
    assert model == ai_extract.AUDIO_MODEL
    assert parts[0] == {"mime_type": "audio/ogg", "data": b"ogg-bytes"}
    assert "2026-12-25" in parts[1]


def test_fruit_picking_is_a_task_of_its_own():
    assert ai_extract.match_task("קטיף תפוזים") == "קטיף"
    assert "קטיף" in ai_extract.EXTRACTION_PROMPT
