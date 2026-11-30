"""Discogs API rate-limit protection.

Discogs allows 60 authenticated requests per minute and signals usage via
three response headers:

- ``X-Discogs-Ratelimit`` (the per-minute cap)
- ``X-Discogs-Ratelimit-Used`` (used so far in the current window)
- ``X-Discogs-Ratelimit-Remaining`` (how many requests we still have)

Hitting zero gets us a 429 with a `Retry-After` and, in practice, a few
seconds of cool-off. A `RateLimitGuard` keeps requests under the cap in two
ways:

- It spaces requests evenly, so that the requests it lets through in any
  minute stay below the cap however many callers wait at once. The headers
  cannot do this alone: they describe responses that have arrived, and
  several hundred concurrent callers all send before the first response
  comes back.
- It watches the headers and sleeps a full window when the remaining count
  is close to zero, which happens when something else spends the same
  token's allowance.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping

logger = logging.getLogger(__name__)

DEFAULT_MIN_REMAINING = 2  # don't go below 2 unless we've just slept
DEFAULT_SLEEP_SECONDS = 60  # Discogs's window is one minute
DEFAULT_LIMIT = 60  # requests per window, used until a response reports the cap
WINDOW_SECONDS = 60
# Share of the cap the guard spends when it spaces requests. The rest is headroom: the
# remaining count in the headers then stays above `min_remaining` while the guard is the
# only user of the token.
PACE_FRACTION = 0.8


class RateLimitGuard:
    """Spaces requests evenly below the per-minute cap, tracks the most recent
    rate-limit headers from a Discogs response and sleeps a full window when
    the next request would risk hitting the floor.

    Intended use:

        guard = RateLimitGuard()
        guard.before_request()              # sleeps if needed
        resp = httpx.get(...)
        guard.update_from_headers(resp.headers)
    """

    def __init__(
        self,
        min_remaining: int = DEFAULT_MIN_REMAINING,
        sleep_seconds: int = DEFAULT_SLEEP_SECONDS,
        sleep_fn=time.sleep,
        clock=time.monotonic,
    ) -> None:
        if min_remaining < 0:
            raise ValueError("min_remaining must be non-negative")
        if sleep_seconds <= 0:
            raise ValueError("sleep_seconds must be positive")
        self.min_remaining = min_remaining
        self.sleep_seconds = sleep_seconds
        self._sleep = sleep_fn
        self._clock = clock
        # Earliest time, on `clock`, at which the next request may start.
        self._next_slot = 0.0
        self.remaining: int | None = None
        self.limit: int | None = None
        self.used: int | None = None
        # Lazily-created so the guard can be used on either sync or async paths
        # without forcing an event loop at construction time.
        self._async_lock: asyncio.Lock | None = None

    def update_from_headers(self, headers: Mapping[str, str]) -> None:
        """Store the most recent header values. Missing headers leave the
        existing values in place — so a single response without these
        headers won't clobber what we knew before.
        """

        if (raw := headers.get("X-Discogs-Ratelimit")) is not None:
            try:
                self.limit = int(raw)
            except ValueError:
                logger.warning("malformed X-Discogs-Ratelimit header: %r", raw)
        if (raw := headers.get("X-Discogs-Ratelimit-Used")) is not None:
            try:
                self.used = int(raw)
            except ValueError:
                logger.warning("malformed X-Discogs-Ratelimit-Used header: %r", raw)
        if (raw := headers.get("X-Discogs-Ratelimit-Remaining")) is not None:
            try:
                self.remaining = int(raw)
            except ValueError:
                logger.warning("malformed X-Discogs-Ratelimit-Remaining header: %r", raw)

    def request_interval(self) -> float:
        """Seconds between the starts of two requests: the window divided by the
        share of the cap the guard spends (1.25 s at Discogs's cap of 60).
        """

        return WINDOW_SECONDS / (PACE_FRACTION * (self.limit or DEFAULT_LIMIT))

    def _seconds_until_next_slot(self) -> float:
        return max(0.0, self._next_slot - self._clock())

    def _claim_slot(self) -> None:
        """Record that a request starts now, which sets when the next one may start."""

        self._next_slot = self._clock() + self.request_interval()

    def before_request(self) -> None:
        """Sleep until the next request may start. Sleeps a full window on top
        if the most recent response indicated we're at risk of hitting the
        limit. After that sleep the per-minute window has reset, so we clear
        `remaining` (otherwise we'd sleep again next call).
        """

        if (wait := self._seconds_until_next_slot()) > 0:
            self._sleep(wait)
        if self.remaining is not None and self.remaining <= self.min_remaining:
            logger.info(
                "Discogs API rate limit at %s/%s — sleeping %ss before next request",
                self.remaining,
                self.limit,
                self.sleep_seconds,
            )
            self._sleep(self.sleep_seconds)
            self.remaining = None
        self._claim_slot()

    async def before_request_async(self) -> None:
        """Async variant: serialised across coroutines via an `asyncio.Lock`, so
        a fan-out of concurrent requests leaves one at a time, one request
        interval apart. Sleeps cooperatively with `asyncio.sleep` rather than
        blocking the event loop.
        """

        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        async with self._async_lock:
            if (wait := self._seconds_until_next_slot()) > 0:
                await asyncio.sleep(wait)
            if self.remaining is not None and self.remaining <= self.min_remaining:
                logger.info(
                    "Discogs API rate limit at %s/%s — sleeping %ss before next request",
                    self.remaining,
                    self.limit,
                    self.sleep_seconds,
                )
                await asyncio.sleep(self.sleep_seconds)
                self.remaining = None
            self._claim_slot()
