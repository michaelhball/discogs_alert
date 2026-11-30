"""Telegram alerter (sendMessage via the Bot API)."""

from __future__ import annotations

import logging

import httpx

from discogs_alert.alert._response import log_alerter_failure
from discogs_alert.alert.base import Alerter

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
HTTP_TIMEOUT_SECONDS = 10


def _retry_after_from_body(resp: httpx.Response) -> float | None:
    """The wait Telegram names for a flood-control refusal: `parameters.retry_after` in the
    JSON body, in seconds. None when the body carries no such number.
    """

    try:
        seconds = float(resp.json()["parameters"]["retry_after"])
    except (KeyError, TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


class TelegramAlerter(Alerter):
    def __init__(self, telegram_token: str, telegram_chat_id: str):
        self.bot_token = telegram_token
        self.bot_chat_id = telegram_chat_id

    def send_alert(self, message_title: str, message_body: str) -> bool:
        # Plain text on purpose: Discogs titles routinely contain Markdown-significant characters
        # (e.g. the `*` disambiguation suffix in "Juicy Zone*"), which made `parse_mode=Markdown`
        # 400 with "can't parse entities" and the alert retry forever. URLs still auto-link.
        text = f"{message_title} ({message_body})"
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        try:
            resp = httpx.post(
                url,
                json={"chat_id": self.bot_chat_id, "text": text},
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            # No traceback or exception text: both contain the request URL, which holds the bot token.
            logger.error("Exception sending telegram message: %s", type(exc).__name__)
            return False
        if resp.status_code != 200:
            self.rate_limit_wait = log_alerter_failure("Telegram", resp.status_code, resp.text, resp.headers)
            if resp.status_code == 429:
                self.rate_limit_wait = _retry_after_from_body(resp) or self.rate_limit_wait
            return False
        self.rate_limit_wait = None
        return True
