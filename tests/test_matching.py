"""gadash/matching.py, and how the WhatsApp conversation uses it."""
import pytest

from gadash import matching, whatsapp
from gadash.models import WorkEntry

from tests.test_whatsapp import _fake_gemini, _pending_fields

CLIENTS = {"משה כהן": 5, "משה לוי": 2, "דוד": 1}
FIELDS = {"צפונית": 3, "חלקה 1": 1, "שוקף": 2}


@pytest.mark.parametrize("heard, known, is_field, expected", [
    ("משה  כהן.",       CLIENTS, False, "משה כהן"),
    ("משה-לוי",         CLIENTS, False, "משה לוי"),
    ("החלקה הצפונית",   FIELDS,  True,  "צפונית"),
    ("חלקת שוקף",       FIELDS,  True,  "שוקף"),
    ("משה",             CLIENTS, False, "משה"),       # two candidates: not ours to pick
    ("הדוד",            CLIENTS, False, "הדוד"),      # ה is kept in people's names
    ("חלקה 2",          FIELDS,  True,  "חלקה 2"),
])
def test_only_trivial_differences_are_fixed_automatically(heard, known, is_field, expected):
    assert matching.canonical(heard, known, is_field) == expected


@pytest.mark.parametrize("heard, known, is_field, expected", [
    ("משה",      CLIENTS, False, ["משה כהן", "משה לוי"]),
    ("משה כהו",  CLIENTS, False, ["משה כהן"]),
    ("משה כהן",  CLIENTS, False, []),   # exists as written
    ("אבי",      CLIENTS, False, []),
    ("חלקה 2",   FIELDS,  True,  []),   # a different number is a different field
])
def test_suggestions(heard, known, is_field, expected):
    assert matching.similar(heard, known, is_field)[:len(expected) or None] == expected


class TestInConversation:

    PHONE = "972500000095"

    def _setup(self, tenant_id):
        from gadash.db import append_work_entry
        from gadash.workers import _add_worker, _link_worker_whatsapp
        _add_worker(tenant_id, "דני", "pw12345")
        _link_worker_whatsapp(tenant_id, "דני", self.PHONE)
        append_work_entry(tenant_id, WorkEntry(client="משה כהן", date="2026-10-20", task="חריש",
                                               field_name="צפונית", entered_by="אורי"))

    def _report(self, monkeypatch, client, field=""):
        _fake_gemini(monkeypatch, {"שם לקוח": client, "שם חלקה": field, "עבודה": "ריסוס"})
        return whatsapp.handle_message(self.PHONE, "דיווח", None)

    def test_trivial_difference_is_replaced_by_the_existing_name(self, mock_gsheet, monkeypatch):
        self._setup(mock_gsheet.tenant_id)
        reply = self._report(monkeypatch, "משה כהן.", "החלקה הצפונית")
        assert _pending_fields(self.PHONE)["שם לקוח"] == "משה כהן"
        assert _pending_fields(self.PHONE)["שם חלקה"] == "צפונית"
        assert "התכוונת" not in reply and len(reply.buttons) == 2

    def test_close_name_is_offered_and_the_button_applies_it(self, mock_gsheet, monkeypatch):
        self._setup(mock_gsheet.tenant_id)
        reply = self._report(monkeypatch, "משה")
        assert _pending_fields(self.PHONE)["שם לקוח"] == "משה"  # not changed without asking
        assert "התכוונת ל*משה כהן*" in reply
        button_id, title = reply.buttons[2]
        assert title == "👤 משה כהן"

        after = whatsapp.handle_message(self.PHONE, title, None, button_id)

        assert _pending_fields(self.PHONE)["שם לקוח"] == "משה כהן"
        assert "התכוונת" not in after and len(after.buttons) == 2

    def test_saving_without_accepting_keeps_the_new_name(self, mock_gsheet, monkeypatch):
        from gadash.db import load_work_entries
        self._setup(mock_gsheet.tenant_id)
        self._report(monkeypatch, "משה")
        whatsapp.handle_message(self.PHONE, "כן", None)
        assert list(load_work_entries(mock_gsheet.tenant_id)["שם לקוח"]) == ["משה כהן", "משה"]

    def test_another_tenants_names_are_never_offered(self, mock_gsheet, monkeypatch):
        import secrets
        from gadash import auth
        from gadash.db import append_work_entry
        self._setup(mock_gsheet.tenant_id)
        other = auth.create_tenant("אחר", "m-" + secrets.token_hex(4), "testpass123",
                                   slug="s-" + secrets.token_hex(4))
        append_work_entry(other, WorkEntry(client="יעקב ישראלי", date="2026-10-20", task="חריש"))
        assert "ישראלי" not in self._report(monkeypatch, "יעקב")
