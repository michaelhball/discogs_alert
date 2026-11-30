"""Pushbullet alerter.

Uses the v2 Pushes API (https://docs.pushbullet.com/#pushes). Deduplication is no
longer this alerter's concern — see `discogs_alert.state.AlertStore`.
"""

from __future__ import annotations

import logging

import httpx

from discogs_alert.alert._response import log_alerter_failure, seconds_until
from discogs_alert.alert.base import Alerter

logger = logging.getLogger(__name__)

PUSHBULLET_API_URL = "https://api.pushbullet.com/v2/pushes"
HTTP_TIMEOUT_SECONDS = 10


class PushbulletAlerter(Alerter):
    def __init__(self, pushbullet_token: str):
        self.pushbullet_token = pushbullet_token

    def send_alert(self, message_title: str, message_body: str) -> bool:
        headers = {"Authorization": f"Bearer {self.pushbullet_token}"}
        message = {"type": "note", "title": message_title, "body": message_body}
        try:
            resp = httpx.post(PUSHBULLET_API_URL, json=message, headers=headers, timeout=HTTP_TIMEOUT_SECONDS)
        except httpx.HTTPError:
            logger.error("Exception sending pushbullet push", exc_info=True)
            return False
        if resp.status_code != 200:
            self.rate_limit_wait = log_alerter_failure("Pushbullet", resp.status_code, resp.content, resp.headers)
            if resp.status_code == 429:
                # Pushbullet names the end of a rate limit as Unix seconds in `X-Ratelimit-Reset`.
                self.rate_limit_wait = seconds_until(resp.headers.get("X-Ratelimit-Reset")) or self.rate_limit_wait
            return False
        self.rate_limit_wait = None
        return True
