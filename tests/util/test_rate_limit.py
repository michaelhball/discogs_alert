import asyncio

import pytest

from discogs_alert.util import rate_limit as da_rate_limit
from discogs_alert.util.rate_limit import RateLimitGuard


class _FakeClock:
    """A clock that only moves when a test, or a recorded sleep, moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _guard(min_remaining=2, sleep_seconds=60):
    """Build a guard whose sleeps are recorded into a list and move a fake clock (instead of actually sleeping)."""

    sleeps = []
    clock = _FakeClock()

    def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds

    guard = RateLimitGuard(min_remaining=min_remaining, sleep_seconds=sleep_seconds, sleep_fn=sleep, clock=clock)
    guard.clock = clock
    return guard, sleeps


def test_init_validates_min_remaining():
    with pytest.raises(ValueError):
        RateLimitGuard(min_remaining=-1)


def test_init_validates_sleep_seconds():
    with pytest.raises(ValueError):
        RateLimitGuard(sleep_seconds=0)


def test_starts_with_no_known_state():
    guard, _ = _guard()
    assert guard.remaining is None
    assert guard.limit is None
    assert guard.used is None


def test_update_from_headers_parses_all_three():
    guard, _ = _guard()
    guard.update_from_headers(
        {
            "X-Discogs-Ratelimit": "60",
            "X-Discogs-Ratelimit-Used": "5",
            "X-Discogs-Ratelimit-Remaining": "55",
        }
    )
    assert guard.limit == 60
    assert guard.used == 5
    assert guard.remaining == 55


def test_update_from_headers_ignores_missing():
    guard, _ = _guard()
    guard.update_from_headers({"X-Discogs-Ratelimit": "60"})
    assert guard.limit == 60
    assert guard.used is None
    assert guard.remaining is None


def test_update_from_headers_ignores_malformed(caplog):
    guard, _ = _guard()
    guard.remaining = 50  # prior known state
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "not-a-number"})
    assert guard.remaining == 50  # untouched


def test_before_request_does_not_sleep_initially():
    guard, sleeps = _guard()
    guard.before_request()
    assert sleeps == []


def test_before_request_does_not_sleep_when_plenty_left():
    guard, sleeps = _guard()
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "30"})
    guard.before_request()
    assert sleeps == []


def test_before_request_sleeps_when_close_to_limit():
    guard, sleeps = _guard(min_remaining=2, sleep_seconds=60)
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "2"})
    guard.before_request()
    assert sleeps == [60]


def test_before_request_clears_remaining_after_sleep():
    """Once we've slept, the per-minute window has reset; we should not sleep
    on the next call without fresh header data.
    """

    guard, sleeps = _guard()
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "1"})
    guard.before_request()
    guard.clock.now += 5  # longer than one request interval, so the second call does not wait for its turn
    guard.before_request()
    assert sleeps == [60]  # only the first call slept


def test_min_remaining_threshold_is_inclusive():
    guard, sleeps = _guard(min_remaining=5)
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "5"})
    guard.before_request()
    assert sleeps == [60]



def test_request_interval_spends_four_fifths_of_the_cap():
    guard, _ = _guard()
    assert guard.request_interval() == pytest.approx(1.25)  # 48 requests a minute at the default cap of 60
    guard.update_from_headers({"X-Discogs-Ratelimit": "30"})
    assert guard.request_interval() == pytest.approx(2.5)
    guard.update_from_headers({"X-Discogs-Ratelimit": "0"})  # a cap of zero is not usable; fall back to the default
    assert guard.request_interval() == pytest.approx(1.25)


def test_back_to_back_requests_start_one_interval_apart():
    guard, sleeps = _guard()
    guard.before_request()
    guard.before_request()
    guard.before_request()
    assert sleeps == [pytest.approx(1.25), pytest.approx(1.25)]


def test_request_after_a_pause_starts_at_once():
    guard, sleeps = _guard()
    guard.before_request()
    guard.clock.now += 1.25
    guard.before_request()
    assert sleeps == []


def test_request_waits_only_for_the_rest_of_the_interval():
    guard, sleeps = _guard()
    guard.before_request()
    guard.clock.now += 1.0
    guard.before_request()
    assert sleeps == [pytest.approx(0.25)]


def _async_guard(monkeypatch: pytest.MonkeyPatch):
    """Build a guard for the async path: `asyncio.sleep` is replaced by one that records the
    wait, moves the fake clock and yields to the other waiting callers without waiting.
    """

    sleeps = []
    clock = _FakeClock()
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds
        await real_sleep(0)

    monkeypatch.setattr(da_rate_limit.asyncio, "sleep", fake_sleep)
    return RateLimitGuard(clock=clock), clock, sleeps


async def test_concurrent_callers_never_exceed_the_cap_in_any_window(monkeypatch: pytest.MonkeyPatch):
    # 347 callers at once is a real wantlist: without spacing every caller sends before the
    # first response reports how much of the cap is left.
    guard, clock, _ = _async_guard(monkeypatch)
    starts = []

    async def caller():
        await guard.before_request_async()
        starts.append(clock.now)

    await asyncio.gather(*(caller() for _ in range(347)))

    assert len(starts) == 347
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:], strict=False)]
    assert min(gaps) == pytest.approx(1.25)
    busiest_minute = max(sum(1 for t in starts if start <= t < start + 60) for start in starts)
    assert busiest_minute == 48  # the cap is 60


async def test_async_request_sleeps_a_full_window_when_close_to_limit(monkeypatch: pytest.MonkeyPatch):
    guard, _, sleeps = _async_guard(monkeypatch)
    guard.update_from_headers({"X-Discogs-Ratelimit-Remaining": "2"})
    await guard.before_request_async()
    assert sleeps == [60]
    assert guard.remaining is None
