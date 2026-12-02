"""Tests for the loop module: `process_release` (per-release alerting flow),
`load_wantlist` (wantlist parsing), and `loop` (orchestration with mocks).

Everything in `loop.py` is async now, so these tests are async too —
pytest-asyncio runs them in `auto` mode (configured in pyproject).
"""

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from discogs_alert import client as da_client, entities as da_entities, loop as da_loop, state as da_state
from discogs_alert.alert import AlerterType, base as da_alert_base


class FakeAnonClient:
    """Stand-in for `AnonClient` returning a canned listings list."""

    def __init__(self, listings: list[da_entities.Listing]):
        self._listings = listings
        self.aclose = AsyncMock()

    async def get_marketplace_listings(self, _release_id: int):
        return list(self._listings)


class FakeUserTokenClient:
    """Stand-in for `UserTokenClient`. By default the stats gate is bypassed
    (returns False) so callers fall through to the marketplace scrape.
    """

    def __init__(self, stats=False, list_items=None):
        self._stats = stats
        self._list_items = list_items or []
        self.aclose = AsyncMock()
        self.rate_limit_remaining = 50

    async def get_release_stats(self, _release_id: int):
        if callable(self._stats):
            return self._stats(_release_id)
        return self._stats

    async def get_list(self, _list_id: int):
        return MagicMock(items=list(self._list_items))


class RecordingAlerter:
    def __init__(self, send_returns: bool = True):
        self.calls: list[tuple] = []
        self.send_returns = send_returns

    def send_alert(self, title: str, body: str) -> bool:
        self.calls.append((title, body))
        return self.send_returns


def _listing(listing_id: int, value_eur: float) -> da_entities.Listing:
    return da_entities.Listing(
        id=listing_id,
        availability=None,
        media_condition=da_entities.CONDITION.NEAR_MINT,
        sleeve_condition=da_entities.CONDITION.NEAR_MINT,
        comment="",
        seller_num_ratings=100,
        seller_avg_rating=100.0,
        seller_ships_from="Germany",
        price=da_entities.ListingPrice(currency="EUR", value=value_eur, shipping=None),
    )


def _release() -> da_entities.Release:
    return da_entities.Release(id=42, display_title="Test Release", price_threshold=100)


def _filters():
    return (
        da_entities.SellerFilters(min_seller_rating=99, min_seller_sales=None),
        da_entities.RecordFilters(
            min_media_condition=da_entities.CONDITION.VERY_GOOD,
            min_sleeve_condition=da_entities.CONDITION.NOT_GRADED,
        ),
        set(),  # whitelist
        set(),  # blacklist
    )


# -- process_release --------------------------------------------------------


async def test_alerts_on_new_listing(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listing = _listing(listing_id=1, value_eur=50)
    client = FakeAnonClient([listing])
    alerter = RecordingAlerter()

    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), client, "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 1
        assert len(alerter.calls) == 1
        assert store.has_seen(1)


async def test_does_not_alert_twice_for_same_listing(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listing = _listing(listing_id=1, value_eur=50)
    alerter = RecordingAlerter()

    with da_state.AlertStore(tmp_path / "state.db") as store:
        await da_loop.process_release(
            _release(), FakeAnonClient([listing]), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        sent = await da_loop.process_release(
            _release(), FakeAnonClient([listing]), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 0
        assert len(alerter.calls) == 1


async def test_skips_listings_above_price_threshold(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listing = _listing(listing_id=1, value_eur=200)  # > threshold of 100
    alerter = RecordingAlerter()

    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), FakeAnonClient([listing]), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 0
        assert alerter.calls == []
        assert not store.has_seen(1)


async def test_skips_listings_unavailable_in_country(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listing = _listing(listing_id=1, value_eur=50)
    listing.availability = "Unavailable in Germany"
    alerter = RecordingAlerter()

    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), FakeAnonClient([listing]), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 0
        assert alerter.calls == []


async def test_does_not_mark_seen_when_alerter_fails(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listing = _listing(listing_id=1, value_eur=50)
    alerter = RecordingAlerter(send_returns=False)

    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), FakeAnonClient([listing]), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 0
        assert len(alerter.calls) == 1
        assert not store.has_seen(1)


async def test_alerts_independently_for_distinct_listings(tmp_path: Path):
    seller, record, wl, bl = _filters()
    listings = [_listing(listing_id=1, value_eur=50), _listing(listing_id=2, value_eur=60)]
    alerter = RecordingAlerter()

    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), FakeAnonClient(listings), "EUR", "Germany", seller, record, wl, bl, alerter, store
        )
        assert sent == 2
        assert {c[0] for c in alerter.calls} == {"Now For Sale: Test Release"}
        assert store.has_seen(1) and store.has_seen(2)


# -- load_wantlist ----------------------------------------------------------


async def test_load_wantlist_from_local_json(tmp_path: Path):
    path = tmp_path / "wl.json"
    path.write_text(
        json.dumps(
            [
                {"id": 1, "display_title": "A", "min_media_condition": "VERY_GOOD"},
                {"id": 2, "display_title": "B", "min_sleeve_condition": "NEAR_MINT", "price_threshold": 50},
                {"id": 3, "display_title": "C"},
            ]
        )
    )
    wl = await da_loop.load_wantlist(wantlist_path=str(path))
    assert [r.id for r in wl] == [1, 2, 3]
    assert wl[0].min_media_condition == da_entities.CONDITION.VERY_GOOD
    assert wl[1].min_sleeve_condition == da_entities.CONDITION.NEAR_MINT
    assert wl[1].price_threshold == 50


async def test_load_wantlist_from_user_token_client():
    """When a `list_id` is provided, the wantlist comes from the Discogs API client."""

    fake_client = FakeUserTokenClient(list_items=[da_entities.Release(id=1, display_title="X")])
    wl = await da_loop.load_wantlist(list_id=42, user_token_client=fake_client)
    assert wl[0].id == 1


async def test_load_wantlist_requires_a_source():
    with pytest.raises(ValueError, match="no wantlist configured"):
        await da_loop.load_wantlist(list_id=None, user_token_client=None, wantlist_path=None)


# -- loop (orchestration) ---------------------------------------------------


async def test_loop_runs_and_calls_process_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """End-to-end-ish: stub out the Discogs clients and verify `loop` walks the
    wantlist and tears down its own clients (since none were passed in).
    """

    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": 1, "display_title": "A"}, {"id": 2, "display_title": "B"}]))

    fake_anon = FakeAnonClient([])
    fake_user_client = FakeUserTokenClient(stats=False)

    process_calls: list[int] = []

    async def fake_process_release(release, *_args, **_kwargs):
        process_calls.append(release.id)
        return 0

    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: fake_anon)
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: fake_user_client)
    monkeypatch.setattr(da_loop, "process_release", fake_process_release)

    await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
    )

    assert sorted(process_calls) == [1, 2]
    fake_anon.aclose.assert_awaited_once()


async def test_loop_tears_down_owned_clients_on_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_anon = FakeAnonClient([])
    fake_user_client = FakeUserTokenClient()

    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: fake_anon)
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: fake_user_client)

    async def boom(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(da_loop, "load_wantlist", boom)

    # Should not raise — `loop` swallows exceptions to keep the schedule alive.
    await da_loop.loop(
        discogs_token="X",
        list_id=42,
        wantlist_path=None,
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
    )

    fake_anon.aclose.assert_awaited_once()


async def test_loop_does_not_close_passed_in_clients(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """When clients are passed in by `__main__._run`, `loop` must NOT close them
    — the caller owns their lifecycle across iterations.
    """

    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": 1, "display_title": "A"}]))

    fake_anon = FakeAnonClient([])
    fake_user_client = FakeUserTokenClient(stats=False)

    async def fake_process_release(*_a, **_k):
        return 0

    monkeypatch.setattr(da_loop, "process_release", fake_process_release)

    await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
        user_token_client=fake_user_client,
        client_anon=fake_anon,
    )

    fake_anon.aclose.assert_not_awaited()
    fake_user_client.aclose.assert_not_awaited()


# -- stats_skip_reason ------------------------------------------------------


def _release_with_threshold(price_threshold=None):
    return da_entities.Release(id=1, display_title="X", price_threshold=price_threshold)


def test_stats_skip_reason_no_listings():
    stats = da_entities.ReleaseStats(num_for_sale=0, lowest_price=None)
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(), "EUR") == "no listings for sale"


def test_stats_skip_reason_blocked_from_sale():
    stats = da_entities.ReleaseStats(num_for_sale=5, blocked_from_sale=True)
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(), "EUR") == "release is blocked from sale"


def test_stats_skip_reason_no_threshold_means_proceed():
    stats = da_entities.ReleaseStats(
        num_for_sale=3, lowest_price=da_entities.ShippingPrice(currency="EUR", value=999)
    )
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(price_threshold=None), "EUR") is None


def test_stats_skip_reason_no_lowest_price_means_proceed():
    stats = da_entities.ReleaseStats(num_for_sale=3, lowest_price=None)
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(price_threshold=10), "EUR") is None


def test_stats_skip_reason_above_threshold_skips(mock_currency_rates):
    stats = da_entities.ReleaseStats(
        num_for_sale=2, lowest_price=da_entities.ShippingPrice(currency="EUR", value=100)
    )
    reason = da_loop.stats_skip_reason(stats, _release_with_threshold(price_threshold=20), "EUR")
    assert reason is not None and "lowest price" in reason


def test_stats_skip_reason_below_threshold_proceeds(mock_currency_rates):
    stats = da_entities.ReleaseStats(
        num_for_sale=2, lowest_price=da_entities.ShippingPrice(currency="EUR", value=15)
    )
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(price_threshold=20), "EUR") is None


def test_stats_skip_reason_currency_conversion(mock_currency_rates, rates):
    stats = da_entities.ReleaseStats(
        num_for_sale=2, lowest_price=da_entities.ShippingPrice(currency="GBP", value=10)
    )
    eur_equiv = 10 / rates["GBP"]
    just_below_threshold = eur_equiv + 1
    just_above_threshold = eur_equiv - 1
    assert (
        da_loop.stats_skip_reason(
            stats, _release_with_threshold(price_threshold=just_below_threshold), "EUR"
        )
        is None
    )
    assert (
        da_loop.stats_skip_reason(
            stats, _release_with_threshold(price_threshold=just_above_threshold), "EUR"
        )
        is not None
    )


def test_stats_skip_reason_unknown_currency_does_not_gate():
    stats = da_entities.ReleaseStats(
        num_for_sale=2, lowest_price=da_entities.ShippingPrice(currency="DOOT", value=10)
    )
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(price_threshold=5), "EUR") is None


async def test_loop_skips_scrape_when_stats_say_no_listings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """When stats says no listings, `process_release` is never called."""

    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": 1, "display_title": "A"}]))

    fake_anon = FakeAnonClient([])
    fake_user_client = FakeUserTokenClient(
        stats=da_entities.ReleaseStats(num_for_sale=0, lowest_price=None),
    )

    process_calls: list[int] = []

    async def fake_process_release(release, *_a, **_k):
        process_calls.append(release.id)
        return 0

    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: fake_anon)
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: fake_user_client)
    monkeypatch.setattr(da_loop, "process_release", fake_process_release)

    await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
    )

    assert process_calls == []  # gate fired, no scrape attempted


async def test_loop_no_stats_gate_flag_disables_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": 1, "display_title": "A"}]))

    fake_anon = FakeAnonClient([])

    class StatsBlowsUp(FakeUserTokenClient):
        async def get_release_stats(self, _release_id: int):
            raise AssertionError("stats gate should be disabled")

    fake_user_client = StatsBlowsUp()

    process_calls: list[int] = []

    async def fake_process_release(release, *_a, **_k):
        process_calls.append(release.id)
        return 0

    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: fake_anon)
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: fake_user_client)
    monkeypatch.setattr(da_loop, "process_release", fake_process_release)

    await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
        use_stats_gate=False,
    )

    assert process_calls == [1]


class Failing403AnonClient:
    """Stand-in for `AnonClient` whose fetches are all blocked by Cloudflare."""

    def __init__(self):
        self.aclose = AsyncMock()

    async def get_marketplace_listings(self, release_id: int):
        raise da_client.MarketplaceFetchError(release_id, 403)


async def test_process_release_counts_every_decision(tmp_path: Path):
    seller, record, wl, bl = _filters()
    alerter = RecordingAlerter()
    listings = [
        _listing(listing_id=1, value_eur=50),  # alerted
        _listing(listing_id=2, value_eur=500),  # above the 100 threshold
        _listing(listing_id=3, value_eur=50),  # already alerted (marked below)
    ]
    stats = da_loop.IterationStats()
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.mark_seen(3, 42, "t", "b")
        sent = await da_loop.process_release(
            _release(), FakeAnonClient(listings), "EUR", "Germany", seller, record, wl, bl, alerter, store, stats=stats
        )
    assert sent == 1
    assert stats.scrapes_attempted == 1 and stats.scrapes_ok == 1
    assert stats.listings_seen == 3
    assert stats.listings_filtered[da_loop.FILTER_PRICE] == 1
    assert stats.listings_filtered[da_loop.FILTER_ALREADY_ALERTED] == 1
    assert stats.alerts_sent == 1 and stats.alerts_failed == 0


async def test_process_release_counts_failed_alert_sends(tmp_path: Path):
    seller, record, wl, bl = _filters()
    stats = da_loop.IterationStats()
    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), FakeAnonClient([_listing(1, 50)]), "EUR", "Germany", seller, record, wl, bl,
            RecordingAlerter(send_returns=False), store, stats=stats,
        )
    assert sent == 0 and stats.alerts_failed == 1 and stats.alerts_sent == 0


async def test_process_release_buckets_marketplace_403(tmp_path: Path):
    seller, record, wl, bl = _filters()
    stats = da_loop.IterationStats()
    with da_state.AlertStore(tmp_path / "state.db") as store:
        sent = await da_loop.process_release(
            _release(), Failing403AnonClient(), "EUR", "Germany", seller, record, wl, bl,
            RecordingAlerter(), store, stats=stats,
        )
    assert sent == 0
    assert stats.scrapes_attempted == 1 and stats.scrapes_ok == 0
    assert stats.scrapes_failed["http_403"] == 1
    assert stats.listings_seen == 0


def test_iteration_stats_cloudflare_heuristic_and_summary():
    stats = da_loop.IterationStats(wantlist_size=10, scrapes_attempted=8, scrapes_ok=2, duration_s=12.34)
    stats.scrapes_failed["http_403"] = 6
    stats.gate_skipped["no_listings"] = 2
    stats.listings_filtered["conditions"] = 5
    stats.alerts_sent = 1
    stats.api_rate_limit_remaining, stats.api_rate_limit = 40, 60
    assert stats.looks_cloudflare_blocked()
    line = stats.summary()
    assert line.startswith("iteration finished in 12.3s (ok)")
    assert "10 releases" in line
    assert "gate skipped 2 (no_listings=2)" in line
    assert "scraped 8 (ok=2, http_403=6)" in line
    assert "listings 0, filtered 5 (conditions=5)" in line
    assert "alerts sent 1, failed 0" in line
    assert "api rate limit 40/60 remaining" in line
    d = stats.as_dict()
    assert d["scrapes_failed"] == {"http_403": 6} and d["outcome"] == "ok"


def test_iteration_stats_no_cloudflare_warning_for_a_few_403s():
    stats = da_loop.IterationStats(scrapes_attempted=100, scrapes_ok=98)
    stats.scrapes_failed["http_403"] = 2
    assert not stats.looks_cloudflare_blocked()


def test_skip_category_buckets():
    assert da_loop.skip_category(da_loop.SKIP_NO_LISTINGS) == "no_listings"
    assert da_loop.skip_category(da_loop.SKIP_BLOCKED) == "blocked"
    assert da_loop.skip_category("lowest price 120.00 EUR > threshold 100") == "above_threshold"


def test_stats_skip_reason_null_num_for_sale_does_not_gate():
    stats = da_entities.ReleaseStats(num_for_sale=None)
    assert da_loop.stats_skip_reason(stats, _release_with_threshold(), "EUR") is None


async def test_loop_aborts_cleanly_when_wantlist_fetch_fails(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """A 401 from the API must produce one ERROR line and an 'error' outcome,
    not a pydantic traceback (which is what `UserList.model_validate(False)` gave)."""

    class Rejecting:
        aclose = AsyncMock()
        rate_limit_remaining = None
        rate_limit = None

        async def get_list(self, _list_id):
            raise da_client.DiscogsApiError("https://api.discogs.com/lists/1", 401, "Invalid consumer token")

    seller, record, wl, bl = _filters()
    with caplog.at_level("DEBUG"):
        stats = await da_loop.loop(
            discogs_token="bad", list_id=1, wantlist_path=None, user_agent="UA", country="Germany",
            currency="EUR", seller_filters=seller, record_filters=record, country_whitelist=wl,
            country_blacklist=bl, alerter_type=AlerterType.PUSHBULLET, alerter_kwargs={"pushbullet_token": "x"},
            state_path=tmp_path / "state.db", user_token_client=Rejecting(), client_anon=FakeAnonClient([]),
        )
    assert stats.outcome == "error" and "token rejected" in stats.error
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("iteration aborted" in r.getMessage() for r in errors)
    assert any(r.getMessage().startswith("iteration finished") for r in errors)
    assert not any("Traceback" in (r.exc_text or "") for r in errors)


async def test_loop_returns_stats_and_logs_summary(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    seller, record, wl, bl = _filters()
    release = _release()
    client = FakeUserTokenClient(stats=False, list_items=[release])
    with caplog.at_level("INFO"):
        stats = await da_loop.loop(
            discogs_token="t", list_id=1, wantlist_path=None, user_agent="UA", country="Germany",
            currency="EUR", seller_filters=seller, record_filters=record, country_whitelist=wl,
            country_blacklist=bl, alerter_type=AlerterType.PUSHBULLET, alerter_kwargs={"pushbullet_token": "x"},
            state_path=tmp_path / "state.db", user_token_client=client, client_anon=FakeAnonClient([_listing(1, 50)]),
        )
    assert stats.outcome == "ok" and stats.wantlist_size == 1 and stats.gate_failed == 1
    assert stats.api_rate_limit_remaining == 50
    summary = [r for r in caplog.records if r.getMessage().startswith("iteration finished")]
    assert len(summary) == 1 and summary[0].levelname == "INFO"
    assert summary[0].iteration["wantlist_size"] == 1  # structured extra for JSON logs


async def test_loop_warns_when_a_small_wantlist_has_every_scrape_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": 1, "display_title": "A"}]))
    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: Failing403AnonClient())
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: FakeUserTokenClient(stats=False))

    stats = await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
    )

    assert stats.scrapes_attempted == 1 and stats.scrapes_ok == 0
    assert "all 1 marketplace scrapes failed" in caplog.text


class RateLimitedAfterAnonClient:
    """Stand-in for `AnonClient`: the first `ok_calls` fetches return no listings, and
    Discogs answers every later fetch with HTTP 429 (too many requests).
    """

    def __init__(self, ok_calls: int, retry_after: float | None = None):
        self.ok_calls = ok_calls
        self.retry_after = retry_after
        self.calls = 0
        self.aclose = AsyncMock()

    async def get_marketplace_listings(self, release_id: int):
        self.calls += 1
        call = self.calls
        await asyncio.sleep(0)  # let the other in-progress releases run, as a real request does
        if call > self.ok_calls:
            raise da_client.MarketplaceFetchError(release_id, 429, retry_after=self.retry_after)
        return []


class CountingUserTokenClient(FakeUserTokenClient):
    """Counts the stats lookups, each of which is one Discogs API request."""

    def __init__(self):
        super().__init__(stats=False)
        self.stats_calls = 0

    async def get_release_stats(self, _release_id: int):
        self.stats_calls += 1
        return False


async def _loop_over_wantlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, releases: int, anon, api, alerter=None):
    if alerter is not None:
        monkeypatch.setattr(da_loop, "get_alerter", lambda *_a, **_kw: alerter)
    wl = tmp_path / "wl.json"
    wl.write_text(json.dumps([{"id": i, "display_title": f"Release {i}"} for i in range(1, releases + 1)]))
    monkeypatch.setattr(da_client, "AnonClient", lambda *_a, **_kw: anon)
    monkeypatch.setattr(da_client, "UserTokenClient", lambda *_a, **_kw: api)
    return await da_loop.loop(
        discogs_token="X",
        list_id=None,
        wantlist_path=str(wl),
        user_agent="UA",
        country="Germany",
        currency="EUR",
        seller_filters=da_entities.SellerFilters(),
        record_filters=da_entities.RecordFilters(),
        country_whitelist=set(),
        country_blacklist=set(),
        alerter_type=AlerterType.PUSHBULLET,
        alerter_kwargs={"pushbullet_token": "T"},
        state_path=tmp_path / "state.db",
        max_concurrency=2,
    )


async def test_loop_stops_marketplace_requests_after_a_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    anon, api = RateLimitedAfterAnonClient(ok_calls=3), CountingUserTokenClient()
    with caplog.at_level("INFO"):
        stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=40, anon=anon, api=api)

    # Two releases are in progress at a time, so at most one more fetch follows the first 429.
    assert 4 <= anon.calls <= 5
    assert stats.scrapes_attempted == anon.calls and stats.scrapes_ok == 3
    assert stats.rate_limit_skipped == 40 - anon.calls
    # A skipped release costs no Discogs API request either.
    assert api.stats_calls == anon.calls

    assert stats.problem() is None  # three releases were checked, so this is not an outage
    resume = datetime.fromtimestamp(stats.marketplace_retry_at).strftime("%H:%M")
    assert stats.shortfall() == (
        f"Discogs rate-limited marketplace requests (HTTP 429): {stats.rate_limit_skipped} of 40 releases "
        f"not checked; requests resume at {resume}"
    )
    assert f"{stats.rate_limit_skipped} of 40 releases were NOT checked" in caplog.text
    assert f"rate limited, {stats.rate_limit_skipped} releases not checked" in stats.summary()


async def test_loop_reports_a_rate_limit_that_let_no_release_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    anon = RateLimitedAfterAnonClient(ok_calls=0)
    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=40, anon=anon, api=CountingUserTokenClient())

    assert anon.calls <= 2 and stats.scrapes_ok == 0
    resume = datetime.fromtimestamp(stats.marketplace_retry_at).strftime("%H:%M")
    assert stats.problem() == (
        f"Discogs is rate-limiting marketplace requests (HTTP 429), so no listings were checked; "
        f"requests resume at {resume}"
    )


async def test_loop_waits_out_the_time_discogs_asks_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Discogs answered the 22nd page of a real check with "Retry-After: 3600". A check a minute
    # later must not request a page: Discogs would refuse it too.
    first_anon = RateLimitedAfterAnonClient(ok_calls=3, retry_after=3600)
    before = time.time()
    api = CountingUserTokenClient()
    first = await _loop_over_wantlist(tmp_path, monkeypatch, releases=40, anon=first_anon, api=api)
    assert before + 3600 <= first.marketplace_retry_at <= time.time() + 3600

    second_anon, second_api = RateLimitedAfterAnonClient(ok_calls=40), CountingUserTokenClient()
    second = await _loop_over_wantlist(tmp_path, monkeypatch, releases=40, anon=second_anon, api=second_api)

    assert second_anon.calls == 0 and second_api.stats_calls == 0
    assert second.rate_limit_skipped == 40 and second.scrapes_attempted == 0
    assert second.marketplace_retry_at == first.marketplace_retry_at
    assert second.problem().startswith("Discogs is rate-limiting marketplace requests (HTTP 429)")
    assert "requests resume at" in second.summary()


async def test_loop_requests_pages_again_once_the_wait_has_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.set_meta(da_loop.MARKETPLACE_RETRY_AT_KEY, repr(time.time() - 1))

    anon = RateLimitedAfterAnonClient(ok_calls=40)
    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=5, anon=anon, api=CountingUserTokenClient())

    assert anon.calls == 5 and stats.scrapes_ok == 5 and stats.rate_limit_skipped == 0
    assert stats.marketplace_retry_at is None and stats.problem() is None
    with da_state.AlertStore(tmp_path / "state.db") as store:
        assert store.get_meta(da_loop.MARKETPLACE_RETRY_AT_KEY) is None


async def test_loop_waits_a_default_time_after_a_429_that_names_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    anon = RateLimitedAfterAnonClient(ok_calls=0)
    before = time.time()
    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=5, anon=anon, api=CountingUserTokenClient())
    wait = stats.marketplace_retry_at - before
    assert da_loop.DEFAULT_RATE_LIMIT_WAIT_SECONDS <= wait <= da_loop.DEFAULT_RATE_LIMIT_WAIT_SECONDS + 5


async def test_loop_caps_an_absurd_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    anon = RateLimitedAfterAnonClient(ok_calls=0, retry_after=10**9)
    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=5, anon=anon, api=CountingUserTokenClient())
    assert stats.marketplace_retry_at <= time.time() + da_loop.MAX_RATE_LIMIT_WAIT_SECONDS


async def test_loop_ignores_a_damaged_stored_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.set_meta(da_loop.MARKETPLACE_RETRY_AT_KEY, "not a number")
    anon = RateLimitedAfterAnonClient(ok_calls=40)
    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=3, anon=anon, api=CountingUserTokenClient())
    assert stats.scrapes_ok == 3


async def test_loop_keeps_scraping_after_failures_other_than_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stats = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=10, anon=Failing403AnonClient(), api=CountingUserTokenClient()
    )

    assert stats.scrapes_attempted == 10 and stats.rate_limit_skipped == 0
    assert stats.shortfall() is None


class TwoListingsAnonClient:
    """Stand-in for `AnonClient`: every release has two listings that match the filters."""

    def __init__(self):
        self.aclose = AsyncMock()

    async def get_marketplace_listings(self, release_id: int):
        return [_listing(release_id * 10 + 1, 50), _listing(release_id * 10 + 2, 60)]


class QuotaAlerter(da_alert_base.Alerter):
    """Stand-in for an alert service with a message quota: it accepts `quota` messages, then
    refuses each further one as one too many and names the seconds until it accepts again.
    """

    def __init__(self, quota: int, wait: float):
        self.quota = quota
        self.wait = wait
        self.accepted: list[str] = []
        self.refused = 0

    def send_alert(self, message_title: str, message_body: str) -> bool:
        if len(self.accepted) >= self.quota:
            self.refused += 1
            self.rate_limit_wait = self.wait
            return False
        self.accepted.append(message_body)
        self.rate_limit_wait = None
        return True


async def test_loop_holds_alerts_after_the_alert_service_refuses_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # ntfy.sh refused 21 messages in one real check: every waiting listing was sent again
    # although the first refusal said the daily quota was used up for another twelve hours.
    alerter = QuotaAlerter(quota=3, wait=44537)
    before = time.time()
    stats = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=5, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )

    assert alerter.refused == 1  # one refusal is enough to stop sending
    assert stats.alerts_sent == 3 and stats.alerts_failed == 0 and stats.alerts_held == 7
    assert before + 44537 <= stats.alerts_retry_at <= time.time() + 44537
    assert stats.problem() is None and stats.shortfall() is None  # the checks themselves work
    assert stats.alert_failure() is None
    assert stats.alert_hold().startswith("Notification limit reached: 7 alerts wait until ")
    assert "held 7 (alert service limit reached; sending resumes at " in stats.summary()
    with da_state.AlertStore(tmp_path / "state.db") as store:
        assert store.count() == 3  # a held listing is not recorded, so a later check sends it

    # A check during the wait sends nothing at all.
    second = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=5, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )
    assert alerter.refused == 1 and len(alerter.accepted) == 3
    assert second.alerts_held == 7 and second.alerts_retry_at == stats.alerts_retry_at


async def test_loop_sends_the_held_alerts_once_the_wait_has_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    alerter = QuotaAlerter(quota=3, wait=44537)
    anon, api = TwoListingsAnonClient(), CountingUserTokenClient()
    await _loop_over_wantlist(tmp_path, monkeypatch, releases=5, anon=anon, api=api, alerter=alerter)
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.set_meta(da_loop.ALERTS_RETRY_AT_KEY_PREFIX + "QuotaAlerter", repr(time.time() - 1))
    alerter.quota = 100

    stats = await _loop_over_wantlist(tmp_path, monkeypatch, releases=5, anon=anon, api=api, alerter=alerter)

    assert stats.alerts_sent == 7 and stats.alerts_held == 0 and stats.alerts_retry_at is None
    assert stats.alert_hold() is None
    assert len(set(alerter.accepted)) == 10  # every listing went out exactly once
    with da_state.AlertStore(tmp_path / "state.db") as store:
        assert store.get_meta(da_loop.ALERTS_RETRY_AT_KEY_PREFIX + "QuotaAlerter") is None


async def test_wait_of_one_alert_service_does_not_hold_another(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.set_meta(da_loop.ALERTS_RETRY_AT_KEY_PREFIX + "NtfyAlerter", repr(time.time() + 3600))
    alerter = QuotaAlerter(quota=100, wait=0)
    stats = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=2, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )
    assert stats.alerts_sent == 4 and stats.alerts_held == 0


class DeadAlerter(da_alert_base.Alerter):
    """Stand-in for an alert service that refuses every message without naming a wait,
    as a service does whose token was revoked.
    """

    def __init__(self):
        self.attempts = 0

    def send_alert(self, message_title: str, message_body: str) -> bool:
        self.attempts += 1
        return False


async def test_loop_stops_sending_after_three_failures_in_a_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A revoked token used to cost one refused request per waiting listing on every check.
    alerter = DeadAlerter()
    stats = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=5, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )

    assert alerter.attempts == 3
    assert stats.alerts_failed == 3 and stats.alerts_held == 7 and stats.alerts_retry_at is None
    assert stats.alert_failure() == "Alerts are failing: 3 sends failed, 7 alerts wait for the next check"
    assert stats.alert_hold() is None  # no time is named, so this is a failure and not a hold

    # No wait is stored: the next check tries again, three times at most.
    await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=5, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )
    assert alerter.attempts == 6


class FlakyAlerter(da_alert_base.Alerter):
    """Stand-in for an alert service that refuses every second message."""

    def __init__(self):
        self.attempts = 0

    def send_alert(self, message_title: str, message_body: str) -> bool:
        self.attempts += 1
        return self.attempts % 2 == 0


async def test_scattered_failures_do_not_stop_the_other_alerts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # One listing whose alert the service rejects must not hold up the listings after it.
    alerter = FlakyAlerter()
    stats = await _loop_over_wantlist(
        tmp_path, monkeypatch, releases=5, anon=TwoListingsAnonClient(), api=CountingUserTokenClient(), alerter=alerter
    )
    assert alerter.attempts == 10
    assert stats.alerts_sent == 5 and stats.alerts_failed == 5 and stats.alerts_held == 0
    assert stats.alert_hold() is None and stats.alert_failure() is None


def test_alert_hold_ends_when_its_time_has_passed():
    assert da_loop.IterationStats(alerts_retry_at=time.time() - 1, alerts_held=3).alert_hold() is None
    hold = da_loop.IterationStats(alerts_retry_at=time.time() + 60).alert_hold()
    assert hold.startswith("Notification limit reached: alerts wait until ")


def test_clock_names_the_date_of_another_day():
    today = datetime.now().replace(hour=14, minute=47, second=0, microsecond=0)
    assert da_loop._clock(today.timestamp()) == "14:47"
    tomorrow = today + timedelta(days=1)
    assert da_loop._clock(tomorrow.timestamp()) == f"{tomorrow.day} {tomorrow.strftime('%b')} 14:47"


async def test_load_wantlist_reads_utf8_regardless_of_the_locale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Windows defaults to cp1252 for text files, which misreads UTF-8 titles.
    path = tmp_path / "wantlist.json"
    path.write_bytes(json.dumps([{"id": 1, "display_title": "Déep² — Ÿ"}], ensure_ascii=False).encode("utf-8"))
    original = Path.read_text

    def strict_read_text(self, encoding=None, errors=None):
        assert encoding == "utf-8"
        return original(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", strict_read_text)
    wantlist = await da_loop.load_wantlist(wantlist_path=str(path))
    assert wantlist[0].display_title == "Déep² — Ÿ"


async def test_process_release_sends_multi_line_titles_on_one_line(tmp_path: Path):
    seller, record, wl, bl = _filters()
    alerter = RecordingAlerter()
    release = da_entities.Release(id=42, display_title="Artist\r\nInjected: header", price_threshold=100)
    with da_state.AlertStore(tmp_path / "state.db") as store:
        await da_loop.process_release(
            release, FakeAnonClient([_listing(listing_id=1, value_eur=50)]), "EUR", "Germany",
            seller, record, wl, bl, alerter, store,
        )
    assert alerter.calls[0][0] == "Now For Sale: Artist Injected: header"


def test_iteration_stats_round_trips_through_its_dict():
    stats = da_loop.IterationStats(wantlist_size=40, scrapes_attempted=4, scrapes_ok=3, rate_limit_skipped=36)
    stats.scrapes_failed["http_429"] += 1
    stats.gate_skipped["no_listings"] += 2
    restored = da_loop.IterationStats.from_dict(json.loads(json.dumps(stats.as_dict())))
    assert restored == stats
    assert restored.scrapes_failed["http_403"] == 0  # a Counter again, not a plain dict


def test_iteration_stats_from_dict_tolerates_other_versions():
    restored = da_loop.IterationStats.from_dict({"scrapes_attempted": 2, "a_key_from_a_newer_version": 1})
    assert restored.scrapes_attempted == 2 and restored.scrapes_ok == 0


def test_iteration_stats_problem():
    assert da_loop.IterationStats(scrapes_attempted=2, scrapes_ok=1).problem() is None
    assert da_loop.IterationStats().problem() is None
    assert da_loop.IterationStats(scrapes_attempted=2).problem() == "all 2 marketplace scrapes failed"
    assert da_loop.IterationStats(outcome="error", error="HTTP 401").problem() == "HTTP 401"
    assert da_loop.IterationStats(outcome="error").problem() == "unknown error"
