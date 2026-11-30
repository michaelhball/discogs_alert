import time
from unittest.mock import MagicMock

import httpx
import pytest

from discogs_alert.alert import pushbullet as da_pushbullet


@pytest.fixture
def alerter() -> da_pushbullet.PushbulletAlerter:
    return da_pushbullet.PushbulletAlerter(pushbullet_token="TEST_TOKEN")


def _fake_post(status_code: int = 200, content: bytes = b"{}", raise_exc=None):
    captured: dict = {}

    def _post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        if raise_exc is not None:
            raise raise_exc
        resp = MagicMock()
        resp.status_code = status_code
        resp.content = content
        return resp

    return _post, captured


def test_send_alert_posts_correct_payload(monkeypatch: pytest.MonkeyPatch, alerter):
    post, captured = _fake_post(200)
    monkeypatch.setattr(httpx, "post", post)

    assert alerter.send_alert("title", "body") is True

    assert captured["url"] == da_pushbullet.PUSHBULLET_API_URL
    assert captured["headers"]["Authorization"] == "Bearer TEST_TOKEN"
    assert captured["timeout"] == da_pushbullet.HTTP_TIMEOUT_SECONDS
    assert captured["json"] == {"type": "note", "title": "title", "body": "body"}


def test_send_alert_returns_false_on_non_200(monkeypatch: pytest.MonkeyPatch, alerter):
    post, _ = _fake_post(429, b'{"error":"rate"}')
    monkeypatch.setattr(httpx, "post", post)
    assert alerter.send_alert("title", "body") is False


def test_send_alert_returns_false_on_request_exception(monkeypatch: pytest.MonkeyPatch, alerter):
    post, _ = _fake_post(raise_exc=httpx.ConnectError("nope"))
    monkeypatch.setattr(httpx, "post", post)
    assert alerter.send_alert("title", "body") is False


def _refusal(status_code: int, headers: dict[str, str]):
    def _post(url, json=None, headers_=None, timeout=None, **_kw):
        resp = MagicMock()
        resp.status_code = status_code
        resp.content = b'{"error":{"code":"ratelimited"}}'
        resp.headers = headers
        return resp

    return _post


def test_rate_limited_send_waits_until_the_reset_time_pushbullet_names(monkeypatch: pytest.MonkeyPatch, alerter):
    # Pushbullet gives the end of a rate limit as Unix seconds in `X-Ratelimit-Reset`, with no `Retry-After`.
    reset_at = time.time() + 1800
    monkeypatch.setattr(httpx, "post", _refusal(429, {"X-Ratelimit-Reset": str(int(reset_at))}))
    assert alerter.send_alert("t", "b") is False
    assert 1790 <= alerter.rate_limit_wait <= 1800


def test_rate_limited_send_without_a_reset_time_waits_the_default(monkeypatch: pytest.MonkeyPatch, alerter):
    monkeypatch.setattr(httpx, "post", _refusal(429, {}))
    assert alerter.send_alert("t", "b") is False
    assert alerter.rate_limit_wait == 300

    monkeypatch.setattr(httpx, "post", _refusal(429, {"X-Ratelimit-Reset": str(int(time.time() - 60))}))
    assert alerter.send_alert("t", "b") is False
    assert alerter.rate_limit_wait == 300  # a reset time in the past says nothing about the wait


def test_dead_token_records_no_wait(monkeypatch: pytest.MonkeyPatch, alerter):
    monkeypatch.setattr(httpx, "post", _refusal(401, {}))
    assert alerter.send_alert("t", "b") is False
    assert alerter.rate_limit_wait is None

