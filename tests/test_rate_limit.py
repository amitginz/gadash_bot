"""The login rate limit counts each visitor separately behind Fly's proxy."""
import pytest

import app as app_module

LIMIT_MESSAGE = "יותר מדי ניסיונות"


@pytest.fixture(autouse=True)
def _fresh_counts():
    app_module._login_attempts.clear()
    yield
    app_module._login_attempts.clear()


def _fail_login(visitor):
    return app_module.app.test_client().post(
        "/login", data={"username": "nobody", "password": "x"},
        headers={"Fly-Client-IP": visitor}).get_data(as_text=True)


def test_one_visitor_failing_does_not_lock_out_another(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "gadash-bot")
    for _ in range(app_module._LOGIN_MAX):
        _fail_login("203.0.113.1")
    assert LIMIT_MESSAGE in _fail_login("203.0.113.1")
    assert LIMIT_MESSAGE not in _fail_login("203.0.113.2")


def test_off_fly_the_header_cannot_be_used_to_dodge_the_limit(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    for i in range(app_module._LOGIN_MAX):
        _fail_login(f"203.0.113.{i}")
    assert LIMIT_MESSAGE in _fail_login("203.0.113.99")
