"""ntfy.sh alerter.

Lowest-friction alerter we ship: no account, no token. The user picks a topic
name (anything random and hard-to-guess works) and subscribes from the ntfy iOS /
Android / desktop / web app. We POST plain HTTP to
``https://ntfy.sh/<topic>`` with the message title in the ``Title`` header and
the message body as the request body — that's the entire setup.

For privacy / reliability, ntfy.sh is also self-hostable; pass
``--ntfy-server=https://ntfy.example.com`` (or ``DA_NTFY_SERVER``) to point at
a custom instance.
"""

from __future__ import annotations

import base64
import logging

import httpx

from discogs_alert.alert._response import log_alerter_failure
from discogs_alert.alert.base import Alerter

logger = logging.getLogger(__name__)

DEFAULT_SERVER = "https://ntfy.sh"
HTTP_TIMEOUT_SECONDS = 10


def encode_header(value: str) -> str:
    """Return `value` as an HTTP header value that ntfy shows unchanged.

    HTTP headers carry ASCII only, and `httpx` rejects anything else. ntfy
    reads RFC 2047 encoded words (``=?UTF-8?B?<base64>?=``) in any header, so
    a title with characters such as "²" or "—" is sent that way. ASCII titles
    pass through untouched.
    """

    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


class NtfyAlerter(Alerter):
    def __init__(self, ntfy_topic: str, ntfy_server: str = DEFAULT_SERVER, ntfy_token: str | None = None):
        if not ntfy_topic:
            raise ValueError("ntfy_topic is required")
        self.ntfy_topic = ntfy_topic
        self.ntfy_server = ntfy_server.rstrip("/")
        self.ntfy_token = ntfy_token

    def send_alert(self, message_title: str, message_body: str) -> bool:
        url = f"{self.ntfy_server}/{self.ntfy_topic}"
        headers = {"Title": encode_header(message_title)}
        if self.ntfy_token:
            headers["Authorization"] = f"Bearer {self.ntfy_token}"
        try:
            resp = httpx.post(
                url, content=message_body.encode("utf-8"), headers=headers, timeout=HTTP_TIMEOUT_SECONDS
            )
        except httpx.HTTPError:
            logger.error("Exception sending ntfy push", exc_info=True)
            return False
        if resp.status_code >= 400:
            self.rate_limit_wait = log_alerter_failure("ntfy", resp.status_code, resp.content, resp.headers)
            return False
        self.rate_limit_wait = None
        return True
