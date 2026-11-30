from unittest.mock import MagicMock

import httpx
import pytest

from discogs_alert.alert import telegram as da_telegram


@pytest.fixture
def alerter() -> da_telegram.TelegramAlerter:
    return da_telegram.TelegramAlerter(telegram_token="TEST_TOKEN", telegram_chat_id="42")


def _fake_post(status_code: int = 200, raise_exc=None):
    captured: dict = {}

    def _post(url, json=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        if raise_exc is not None:
            raise raise_exc
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = "{}"
        return resp

    return _post, captured


def test_send_alert_posts_correct_payload(monkeypatch: pytest.MonkeyPatch, alerter):
    post, captured = _fake_post()
    monkeypatch.setattr(httpx, "post", post)

    assert alerter.send_alert("title", "body") is True
    assert captured["url"] == f"{da_telegram.TELEGRAM_API_BASE}/botTEST_TOKEN/sendMessage"
    assert captured["json"]["chat_id"] == "42"
    assert "parse_mode" not in captured["json"]  # plain text: Markdown broke on titles like "Juicy Zone*"
    assert captured["json"]["text"] == "title (body)"
    assert captured["timeout"] == da_telegram.HTTP_TIMEOUT_SECONDS


def test_send_alert_markdown_characters_sent_verbatim(monkeypatch: pytest.MonkeyPatch, alerter):
    post, captured = _fake_post()
    monkeypatch.setattr(httpx, "post", post)

    assert alerter.send_alert("Juicy Zone* - Vol. 03 (€69.00)", "https://www.discogs.com/sell/item/1") is True
    assert captured["json"]["text"].startswith("Juicy Zone* - Vol. 03")


def test_send_alert_returns_false_on_non_200(monkeypatch: pytest.MonkeyPatch, alerter):
    post, _ = _fake_post(status_code=400)
    monkeypatch.setattr(httpx, "post", post)
    assert alerter.send_alert("title", "body") is False


def test_send_alert_returns_false_on_request_exception(monkeypatch: pytest.MonkeyPatch, alerter):
    post, _ = _fake_post(raise_exc=httpx.ConnectError("nope"))
    monkeypatch.setattr(httpx, "post", post)
    assert alerter.send_alert("title", "body") is False


def test_connection_error_log_omits_the_bot_token(monkeypatch: pytest.MonkeyPatch, alerter, caplog):
    error = httpx.ConnectError("POST /botTEST_TOKEN/sendMessage failed")
    post, _ = _fake_post(raise_exc=error)
    monkeypatch.setattr(httpx, "post", post)

    assert alerter.send_alert("title", "body") is False
    assert "ConnectError" in caplog.text
    assert "TEST_TOKEN" not in caplog.text


def _flood_refusal(body: dict):
    def _post(url, json=None, timeout=None):
        return httpx.Response(429, json=body)

    return _post


def test_flood_control_refusal_waits_the_seconds_telegram_names(monkeypatch: pytest.MonkeyPatch, alerter):
    # Telegram names the wait in the JSON body (`parameters.retry_after`), not in a header.
    body = {
        "ok": False,
        "error_code": 429,
        "description": "Too Many Requests: retry after 37",
        "parameters": {"retry_after": 37},
    }
    monkeypatch.setattr(httpx, "post", _flood_refusal(body))
    assert alerter.send_alert("t", "b") is False
    assert alerter.rate_limit_wait == 37


def test_flood_control_refusal_without_a_wait_uses_the_default(monkeypatch: pytest.MonkeyPatch, alerter):
    monkeypatch.setattr(httpx, "post", _flood_refusal({"ok": False, "error_code": 429}))
    assert alerter.send_alert("t", "b") is False
    assert alerter.rate_limit_wait == 300

