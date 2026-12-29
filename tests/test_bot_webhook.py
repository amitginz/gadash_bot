"""The Telegram webhook hands each update to the bot's own event loop."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

import app as app_module
import gadash.bot as bot
from gadash.models_db import db
from gadash.workers import _get_worker_by_telegram_id


class _FakeTelegramApp:
    """Stands in for the PTB application: queries the database the way the
    handlers do, then awaits the way a reply does."""

    bot = None

    def __init__(self):
        self.events = []

    async def process_update(self, update):
        n = update.update_id
        self.events.append(("start", n))
        _get_worker_by_telegram_id(update.effective_user.id)
        await asyncio.sleep(0.02)
        self.events.append(("end", n))


@pytest.fixture
def telegram(monkeypatch):
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    fake = _FakeTelegramApp()
    monkeypatch.setenv("BOT_TOKEN", "test-token")
    monkeypatch.setattr(bot, "_telegram_app", fake)
    monkeypatch.setattr(bot, "_telegram_loop", loop)
    monkeypatch.setattr(
        "telegram.Update.de_json",
        lambda data, _bot: SimpleNamespace(
            update_id=data["update_id"], effective_user=SimpleNamespace(id=data["user"])),
    )
    yield fake
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def _post(updates):
    """From a new thread, as gunicorn serves a request: inside the test's own
    app context the request would not push (and tear down) its own."""
    statuses = []

    def send():
        client = app_module.app.test_client()
        for n, user in updates:
            r = client.post("/webhook/test-token", json={"update_id": n, "user": user})
            statuses.append(r.status_code)

    thread = threading.Thread(target=send)
    thread.start()
    thread.join(timeout=10)
    assert statuses and set(statuses) == {200}


def _wait_for(fake, count):
    deadline = time.time() + 10
    while sum(kind == "end" for kind, _ in fake.events) < count:
        assert time.time() < deadline, "updates were not processed"
        time.sleep(0.01)


def test_updates_give_their_database_connections_back(telegram):
    before = db.engine.pool.checkedout()
    # More than the pool holds (5 + 10 overflow), each from a different person.
    _post((n, n) for n in range(12))
    _wait_for(telegram, 12)
    time.sleep(0.1)
    assert db.engine.pool.checkedout() == before


def test_one_persons_updates_run_one_at_a_time(telegram):
    _post([(1, 7), (2, 7), (3, 7)])
    _wait_for(telegram, 3)
    assert telegram.events == [(kind, n) for n in (1, 2, 3) for kind in ("start", "end")]
