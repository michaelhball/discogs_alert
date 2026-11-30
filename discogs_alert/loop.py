"""Per-iteration loop logic.

The loop is async: stats-gate calls fan out to ``/marketplace/stats``
concurrently (cheap API), and the marketplace scrapes that survive the gate
fan out to ``/sell/release/...`` under a semaphore that caps Cloudflare-
facing parallelism. With a 100-release wantlist this turns ~30s of
sequential work into a few seconds of parallel work.

Two clients live across iterations and are passed in by ``__main__.main``:
``UserTokenClient`` and ``AnonClient``. Recreating them every iteration
would force a TLS handshake on every call; reusing them amortises the
handshake cost.

Everything an iteration does is counted in an ``IterationStats`` and logged
as one summary line at the end (``iteration finished in 22.1s: …``), so a
launchd/cron ``--once`` run explains itself in a single grep-able line and
Cloudflare blocks (HTTP 403 bursts) are called out explicitly.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import time
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from discogs_alert import client as da_client, entities as da_entities, state as da_state
from discogs_alert.alert import Alerter, AlerterType, get_alerter
from discogs_alert.util import constants as dac, currency as da_currency, logging as da_logging
from discogs_alert.util.wantlist_directives import apply_directives

logger = logging.getLogger(__name__)

DEFAULT_MAX_CONCURRENCY = 6

# Stats-gate skip reasons (returned by `stats_skip_reason`, counted in the summary).
SKIP_NO_LISTINGS = "no listings for sale"
SKIP_BLOCKED = "release is blocked from sale"
SKIP_ABOVE_THRESHOLD = "above threshold"  # prefix; the full reason carries the numbers

# Listing filter outcomes (counted in the summary).
FILTER_UNAVAILABLE = "unavailable"
FILTER_CONDITIONS = "conditions"
FILTER_PRICE = "price"
FILTER_ALREADY_ALERTED = "already_alerted"

# The label `MarketplaceFetchError.kind` gives a marketplace page answered with HTTP 429
# (too many requests). One such answer stops the iteration's remaining marketplace requests.
MARKETPLACE_RATE_LIMITED = "http_429"

# Key in the alert store's metadata for the time (Unix seconds) before which Discogs asked
# for no more marketplace requests. It lives in the store so that a restart, or a `--once`
# run under cron, keeps to the wait.
MARKETPLACE_RETRY_AT_KEY = "marketplace_retry_at"
# Start of the metadata key for the time (Unix seconds) before which the alert service asked
# for no more messages. The alerter's class name completes the key, so a wait that one
# service asked for does not hold alerts after the user moves to another service.
ALERTS_RETRY_AT_KEY_PREFIX = "alerts_retry_at:"
# After this many failed sends in a row, an iteration sends no further alert. A dead token or
# an outage then costs three requests per iteration instead of one per waiting listing.
MAX_ALERT_FAILURES_IN_A_ROW = 3
# The wait after an HTTP 429 that names none, and the longest wait the loop accepts.
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 15 * 60
MAX_RATE_LIMIT_WAIT_SECONDS = 24 * 60 * 60

# A 403 burst this large is Cloudflare bot detection, not a per-release oddity.
CLOUDFLARE_WARN_MIN_403 = 3
CLOUDFLARE_WARN_MIN_FRACTION = 0.25


@dataclasses.dataclass
class IterationStats:
    """Everything one loop iteration did, for the summary line / JSON extra /
    heartbeat file. Counters are plain ints and ``Counter``s so it serialises
    with ``as_dict()``.
    """

    started_at: float = dataclasses.field(default_factory=time.time)
    duration_s: float = 0.0
    outcome: str = "ok"  # "ok" | "error"
    error: str | None = None
    wantlist_size: int = 0
    gate_checked: int = 0
    gate_failed: int = 0  # stats lookup failed → scraped anyway
    gate_skipped: Counter = dataclasses.field(default_factory=Counter)  # reason → count
    scrapes_attempted: int = 0
    scrapes_ok: int = 0
    scrapes_failed: Counter = dataclasses.field(default_factory=Counter)  # http_403 / http_502 / transport
    rate_limit_skipped: int = 0  # releases left unchecked after Discogs answered a scrape with HTTP 429
    marketplace_retry_at: float | None = None  # Unix time before which Discogs asked for no marketplace requests
    listings_seen: int = 0
    listings_filtered: Counter = dataclasses.field(default_factory=Counter)  # filter outcome → count
    alerts_sent: int = 0
    alerts_failed: int = 0
    alerts_held: int = 0  # matching listings not sent: the service asked for a wait, or sends kept failing
    alert_failure_streak: int = 0  # failed sends in a row, up to MAX_ALERT_FAILURES_IN_A_ROW
    alerts_retry_at: float | None = None  # Unix time before which the alert service asked for no messages
    release_errors: int = 0
    api_rate_limit_remaining: int | None = None
    api_rate_limit: int | None = None

    def as_dict(self) -> dict:
        # Not `dataclasses.asdict`: it rebuilds a Counter from its items() and
        # ends up counting the (key, value) tuples instead of copying them.
        d = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        for key in ("gate_skipped", "scrapes_failed", "listings_filtered"):
            d[key] = dict(sorted(d[key].items()))
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IterationStats:
        """Rebuild an iteration's stats from ``as_dict()`` output, as the heartbeat
        file stores it. Unknown keys are ignored and missing keys keep their
        defaults, so a file written by another version still loads.
        """

        known = {f.name for f in dataclasses.fields(cls)}
        kwargs = {key: value for key, value in data.items() if key in known}
        for key in ("gate_skipped", "scrapes_failed", "listings_filtered"):
            if key in kwargs:
                kwargs[key] = Counter(kwargs[key])
        return cls(**kwargs)

    @staticmethod
    def _fmt(counter: Counter) -> str:
        return ", ".join(f"{k}={v}" for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))

    def summary(self) -> str:
        """One human-readable line. Grep for ``iteration finished``."""

        parts = [f"iteration finished in {self.duration_s:.1f}s ({self.outcome})"]
        if self.error:
            parts.append(f"error: {self.error}")
        parts.append(f"{self.wantlist_size} releases")
        gate = f"gate skipped {sum(self.gate_skipped.values())}"
        if self.gate_skipped:
            gate += f" ({self._fmt(self.gate_skipped)})"
        if self.gate_failed:
            gate += f", gate lookups failed {self.gate_failed}"
        parts.append(gate)
        scr = f"scraped {self.scrapes_attempted} (ok={self.scrapes_ok}"
        if self.scrapes_failed:
            scr += f", {self._fmt(self.scrapes_failed)}"
        parts.append(scr + ")")
        if self.rate_limit_skipped:
            parts.append(f"rate limited, {self.rate_limit_skipped} releases not checked{self._retry_note()}")
        lst = f"listings {self.listings_seen}, filtered {sum(self.listings_filtered.values())}"
        if self.listings_filtered:
            lst += f" ({self._fmt(self.listings_filtered)})"
        parts.append(lst)
        alerts = f"alerts sent {self.alerts_sent}, failed {self.alerts_failed}"
        if self.alerts_held:
            alerts += f", held {self.alerts_held}"
        if self.alerts_retry_at is not None:
            alerts += f" (alert service limit reached; sending resumes at {_clock(self.alerts_retry_at)})"
        parts.append(alerts)
        if self.release_errors:
            parts.append(f"release errors {self.release_errors}")
        if self.api_rate_limit_remaining is not None:
            parts.append(f"api rate limit {self.api_rate_limit_remaining}/{self.api_rate_limit} remaining")
        return "; ".join(parts)

    def problem(self) -> str | None:
        """Why this iteration checked nothing, in one line, or None if it worked."""

        if self.outcome != "ok":
            return self.error or "unknown error"
        if self.rate_limit_skipped and self.scrapes_ok == 0:
            return (
                "Discogs is rate-limiting marketplace requests (HTTP 429), so no listings were checked"
                + self._retry_note()
            )
        if self.scrapes_attempted > 0 and self.scrapes_ok == 0:
            return f"all {self.scrapes_attempted} marketplace scrapes failed"
        return None

    def _retry_note(self) -> str:
        """When marketplace requests resume, as local time, or "" when Discogs named no wait."""

        if self.marketplace_retry_at is None:
            return ""
        return f"; requests resume at {_clock(self.marketplace_retry_at)}"

    def alert_hold(self) -> str | None:
        """Why alerts are not going out although everything works, in one line, or
        None when alerts go out. The alert service has refused a message as one too
        many and named a time; the listings found until then are sent after it.
        """

        if self.alerts_retry_at is None or self.alerts_retry_at <= time.time():
            return None
        waiting = f"{self.alerts_held} alerts wait" if self.alerts_held else "alerts wait"
        return f"Notification limit reached: {waiting} until {_clock(self.alerts_retry_at)}"

    def alert_failure(self) -> str | None:
        """What went wrong with the alerts, in one line, when sends failed several times
        in a row and the iteration stopped sending; None otherwise. Unlike a hold, the
        service named no time at which sending works again.
        """

        if self.alert_failure_streak < MAX_ALERT_FAILURES_IN_A_ROW:
            return None
        waiting = f"{self.alerts_held} alerts wait for the next check"
        return f"Alerts are failing: {self.alerts_failed} sends failed, {waiting}"

    def shortfall(self) -> str | None:
        """What an iteration that did check listings left unchecked, in one line, or None."""

        if self.rate_limit_skipped:
            return (
                f"Discogs rate-limited marketplace requests (HTTP 429): "
                f"{self.rate_limit_skipped} of {self.wantlist_size} releases not checked{self._retry_note()}"
            )
        return None

    @property
    def marketplace_rate_limited(self) -> bool:
        return self.scrapes_failed.get(MARKETPLACE_RATE_LIMITED, 0) > 0

    @property
    def cloudflare_blocked(self) -> int:
        return self.scrapes_failed.get("http_403", 0)

    def looks_cloudflare_blocked(self) -> bool:
        n = self.cloudflare_blocked
        return n >= CLOUDFLARE_WARN_MIN_403 and n >= CLOUDFLARE_WARN_MIN_FRACTION * max(1, self.scrapes_attempted)


def _clock(timestamp: float) -> str:
    """A Unix time as local time of day, with the date when the day is not today."""

    when = datetime.fromtimestamp(timestamp)
    if when.date() == datetime.now().date():
        return when.strftime("%H:%M")
    return f"{when.day} {when.strftime('%b %H:%M')}"


async def load_wantlist(
    list_id: int | None = None,
    user_token_client: da_client.UserTokenClient | None = None,
    wantlist_path: str | None = None,
) -> list[da_entities.Release]:
    """Load the user's wantlist from one of two sources, as a list of `Release`
    objects.

    Each loaded release is then passed through `apply_directives`, which lifts
    `@max=…` / `@media=…` / `@sleeve=…` tokens out of its `comment` onto the
    matching dataclass fields. Explicit JSON-level fields win over directives,
    so `wantlist.json` users are unaffected.
    """

    if list_id is not None and user_token_client is not None:
        user_list = await user_token_client.get_list(list_id)
        return [apply_directives(r) for r in user_list.items]
    if wantlist_path is None:
        raise ValueError("no wantlist configured: set wantlist.list_id or wantlist.path")

    # The wantlist.json schema accepts condition fields as their string names
    # (e.g. "VERY_GOOD"); pydantic's `Release.model_validate` accepts both the
    # IntEnum value and the name, so we can pass the dict through directly.
    wantlist: list = []
    for release_dict in json.loads(Path(wantlist_path).read_text(encoding="utf-8")):
        if (mmc := release_dict.get("min_media_condition")) is not None and isinstance(mmc, str):
            release_dict["min_media_condition"] = da_entities.CONDITION[mmc]
        if (msc := release_dict.get("min_sleeve_condition")) is not None and isinstance(msc, str):
            release_dict["min_sleeve_condition"] = da_entities.CONDITION[msc]
        wantlist.append(apply_directives(da_entities.Release.model_validate(release_dict)))
    return wantlist


def stats_skip_reason(
    stats: da_entities.ReleaseStats, release: da_entities.Release, currency: str
) -> str | None:
    """Return a human-readable reason to skip the marketplace scrape for a release based
    on its lightweight `/marketplace/stats/{release_id}` summary. ``None`` means "don't
    skip — go scrape the marketplace page".
    """

    if stats.num_for_sale == 0:
        return SKIP_NO_LISTINGS
    if stats.blocked_from_sale:
        return SKIP_BLOCKED
    if stats.num_for_sale is None:
        # Discogs returned null: unknown, so don't gate — scrape to be sure.
        return None
    if release.price_threshold is None or stats.lowest_price is None:
        return None
    try:
        # Currency conversion is sync (cheap when cached, rare when not). Run
        # it in a thread when uncached so we don't block the event loop.
        lowest = da_currency.convert_currency(
            stats.lowest_price.value, stats.lowest_price.currency, currency
        )
    except da_currency.InvalidCurrencyException:
        # Unknown stats currency: don't gate on price.
        return None
    except da_currency.CurrencyProviderError:
        # Provider unreachable and no cache. Don't gate on price; let the full
        # scrape happen so we still notice listings.
        logger.warning("currency provider unreachable; skipping price gate", exc_info=True)
        return None
    if lowest > release.price_threshold:
        return f"lowest price {lowest:.2f} {currency} > threshold {release.price_threshold}"
    return None


def skip_category(reason: str) -> str:
    """Bucket a `stats_skip_reason` string for the summary counters."""

    if reason == SKIP_NO_LISTINGS:
        return "no_listings"
    if reason == SKIP_BLOCKED:
        return "blocked"
    if reason.startswith("lowest price"):
        return "above_threshold"
    return "other"


async def process_release(
    release: da_entities.Release,
    client_anon: da_client.AnonClient,
    currency: str,
    country: str,
    seller_filters: da_entities.SellerFilters,
    record_filters: da_entities.RecordFilters,
    country_whitelist: set[str],
    country_blacklist: set[str],
    alerter: Alerter,
    store: da_state.AlertStore,
    verbose: bool = False,
    stats: IterationStats | None = None,
) -> int:
    """Find listings for a single release that satisfy the user's filters,
    alert on them if we haven't already, and record successful alerts in the
    local store. Returns the number of new alerts sent.

    Every decision is counted in ``stats`` (a throwaway one is used if the
    caller doesn't pass one) and logged at DEBUG with structured extras.
    """

    stats = stats if stats is not None else IterationStats()
    rel = {"release_id": release.id, "release": release.display_title}

    stats.scrapes_attempted += 1
    try:
        listings = await client_anon.get_marketplace_listings(release.id)
    except da_client.MarketplaceFetchError as exc:
        stats.scrapes_failed[exc.kind] += 1
        if exc.kind == MARKETPLACE_RATE_LIMITED:
            _record_rate_limit_wait(store, stats, exc.retry_after)
        # One DEBUG line per failure; the iteration summary carries the counts and
        # the Cloudflare warning, so the log isn't a wall of identical WARNINGs.
        logger.debug("%s", exc, extra={**rel, "status": exc.status})
        return 0
    stats.scrapes_ok += 1
    stats.listings_seen += len(listings)

    new_alerts = 0
    matched = 0
    for listing in listings:
        try:
            listing = listing.convert_currency(currency)
        except Exception:
            logger.warning("Currency conversion failed; continuing without.", exc_info=True)

        lst = {**rel, "listing_id": listing.id, "listing_url": listing.url}
        if listing.is_definitely_unavailable(country):
            stats.listings_filtered[FILTER_UNAVAILABLE] += 1
            logger.debug("listing %s for %s: unavailable in %s", listing.id, release.display_title, country, extra=lst)
            continue

        if not da_entities.conditions_satisfied(
            listing, release, seller_filters, record_filters, country_whitelist, country_blacklist
        ):
            stats.listings_filtered[FILTER_CONDITIONS] += 1
            logger.debug("listing %s for %s: filtered by conditions", listing.id, release.display_title, extra=lst)
            continue

        if listing.price.currency == currency and listing.price_is_above_threshold(release.price_threshold):
            stats.listings_filtered[FILTER_PRICE] += 1
            logger.debug(
                "listing %s for %s: %.2f %s above threshold %s",
                listing.id, release.display_title, listing.total_price, currency, release.price_threshold,
                extra=lst,
            )
            continue

        matched += 1
        if store.has_seen(listing.id):
            stats.listings_filtered[FILTER_ALREADY_ALERTED] += 1
            logger.debug("listing %s for %s: already alerted", listing.id, release.display_title, extra=lst)
            continue

        # One line only: a line break in a title is rejected by the email and HTTP
        # header rules that the Gmail and ntfy alerters send the title through.
        message_title = " ".join(f"Now For Sale: {release.display_title}".split())
        message_body = f"Listing available: {listing.url}"
        price_string = f"{dac.CURRENCIES_REVERSED[listing.price.currency]}{listing.total_price:.2f}"
        logger.info("%s (%s) — %s", message_title, price_string, message_body, extra=lst)
        if stats.alerts_retry_at is not None or stats.alert_failure_streak >= MAX_ALERT_FAILURES_IN_A_ROW:
            # The alert service asked the sender to wait, or the last sends all failed. The
            # listing stays unrecorded, so a later iteration sends it.
            stats.alerts_held += 1
            continue
        # Alerters are sync (HTTP calls inside, but rare and serial). If they
        # become a bottleneck, wrap in `asyncio.to_thread`.
        if alerter.send_alert(message_title, message_body):
            store.mark_seen(listing.id, release.id, message_title, message_body)
            stats.alerts_sent += 1
            stats.alert_failure_streak = 0
            new_alerts += 1
        elif (wait := getattr(alerter, "rate_limit_wait", None)) is not None:
            stats.alerts_retry_at = hold_alerts(store, alerter, wait)
            stats.alerts_held += 1
            logger.warning(
                "the alert service refused a message as one too many; holding alerts until %s",
                _clock(stats.alerts_retry_at or time.time()), extra=lst,
            )
        else:
            stats.alerts_failed += 1
            stats.alert_failure_streak += 1
            logger.warning(
                "alert via %s failed for listing %s (%s); will retry next iteration",
                type(alerter).__name__, listing.id, release.display_title, extra=lst,
            )
            if stats.alert_failure_streak == MAX_ALERT_FAILURES_IN_A_ROW:
                logger.warning(
                    "%d alerts in a row failed; this iteration sends no further alert",
                    MAX_ALERT_FAILURES_IN_A_ROW,
                )

    logger.debug(
        "release %s (%s): %d listing(s), %d matched, %d alerted",
        release.id, release.display_title, len(listings), matched, new_alerts, extra=rel,
    )
    return new_alerts


def _record_rate_limit_wait(store: da_state.AlertStore, stats: IterationStats, retry_after: float | None) -> None:
    """Store the time before which Discogs asked for no more marketplace requests:
    the response's ``Retry-After``, or a default wait when the response names none.
    """

    wait = DEFAULT_RATE_LIMIT_WAIT_SECONDS if retry_after is None else retry_after
    retry_at = time.time() + min(wait, MAX_RATE_LIMIT_WAIT_SECONDS)
    if stats.marketplace_retry_at is None or retry_at > stats.marketplace_retry_at:
        stats.marketplace_retry_at = retry_at
        store.set_meta(MARKETPLACE_RETRY_AT_KEY, repr(retry_at))


def _pending_wait(store: da_state.AlertStore, key: str) -> float | None:
    """The time stored under ``key`` before which a service asked for no requests, or
    None when there is no such time or it has passed (the stored value is then removed).
    """

    raw = store.get_meta(key)
    if raw is None:
        return None
    try:
        retry_at = float(raw)
    except ValueError:
        retry_at = 0.0
    if retry_at <= time.time():
        store.delete_meta(key)
        return None
    return retry_at


def _alerts_retry_at_key(alerter: Alerter) -> str:
    return ALERTS_RETRY_AT_KEY_PREFIX + type(alerter).__name__


def alerts_held_until(store: da_state.AlertStore, alerter: Alerter) -> float | None:
    """The time before which the alert service asked for no more messages, or None
    when messages may be sent.
    """

    return _pending_wait(store, _alerts_retry_at_key(alerter))


def hold_alerts(store: da_state.AlertStore, alerter: Alerter, wait: float) -> float:
    """Store and return the time, ``wait`` seconds ahead, before which the alert
    service asked for no more messages.
    """

    retry_at = time.time() + min(wait, MAX_RATE_LIMIT_WAIT_SECONDS)
    store.set_meta(_alerts_retry_at_key(alerter), repr(retry_at))
    return retry_at


async def _gated_process_release(
    semaphore: asyncio.Semaphore,
    release: da_entities.Release,
    user_token_client: da_client.UserTokenClient,
    client_anon: da_client.AnonClient,
    currency: str,
    country: str,
    seller_filters: da_entities.SellerFilters,
    record_filters: da_entities.RecordFilters,
    country_whitelist: set[str],
    country_blacklist: set[str],
    alerter: Alerter,
    store: da_state.AlertStore,
    use_stats_gate: bool,
    verbose: bool,
    stats: IterationStats,
) -> int:
    """One release end-to-end: optional /marketplace/stats gate, then a
    marketplace scrape if the gate doesn't skip.

    The semaphore covers the gate as well as the scrape, so only
    ``max_concurrency`` releases are in progress at a time. Every other release
    is still waiting when Discogs answers a scrape with HTTP 429, and is then
    skipped without a request: more requests would be rejected as well and
    would lengthen the rate limit.
    """

    async with semaphore:
        if stats.marketplace_rate_limited:
            stats.rate_limit_skipped += 1
            return 0

        if use_stats_gate:
            stats.gate_checked += 1
            release_stats = await user_token_client.get_release_stats(release.id)
            if not isinstance(release_stats, da_entities.ReleaseStats):
                stats.gate_failed += 1
                logger.debug("stats lookup failed for release %s; scraping anyway", release.id)
            else:
                skip_reason = stats_skip_reason(release_stats, release, currency)
                if skip_reason is not None:
                    stats.gate_skipped[skip_category(skip_reason)] += 1
                    logger.debug(
                        "skipping marketplace scrape for %s: %s", release.display_title, skip_reason,
                        extra={"release_id": release.id, "skip_reason": skip_reason},
                    )
                    return 0

        if stats.marketplace_rate_limited:
            stats.rate_limit_skipped += 1
            return 0
        return await process_release(
            release, client_anon, currency, country,
            seller_filters, record_filters, country_whitelist, country_blacklist,
            alerter, store, verbose=verbose, stats=stats,
        )


async def loop(
    discogs_token: str,
    list_id: int | None,
    wantlist_path: str | None,
    user_agent: str,
    country: str,
    currency: str,
    seller_filters: da_entities.SellerFilters,
    record_filters: da_entities.RecordFilters,
    country_whitelist: set[str],
    country_blacklist: set[str],
    alerter_type: str | AlerterType,
    alerter_kwargs: dict[str, Any],
    state_path: Path | None = None,
    use_stats_gate: bool = True,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    prune_after_days: int = 90,
    user_token_client: da_client.UserTokenClient | None = None,
    client_anon: da_client.AnonClient | None = None,
    verbose: bool = False,
) -> IterationStats:
    """One loop iteration. Async: fans out the per-release work via
    ``asyncio.gather`` with a semaphore that caps Cloudflare-facing parallelism.

    The two HTTP clients (``UserTokenClient``, ``AnonClient``) can be passed in
    so that the long-lived process holding them survives across iterations.
    If they aren't passed, this function makes its own and closes them at the
    end — that path is fine for ``--once`` runs but inefficient for repeated
    iterations.

    Returns the iteration's ``IterationStats`` (also logged as one summary line).
    """

    with da_logging.run_context():
        stats = IterationStats()
        start_time = time.time()
        logger.debug("iteration starting")

        own_clients = user_token_client is None and client_anon is None
        if own_clients:
            client_anon = da_client.AnonClient(user_agent)
            user_token_client = da_client.UserTokenClient(user_agent, discogs_token)
        if user_token_client is None or client_anon is None:
            raise ValueError("pass both user_token_client and client_anon, or neither")

        try:
            alerter = get_alerter(alerter_type, alerter_kwargs)
            with da_state.AlertStore(state_path) as store:
                if prune_after_days > 0:
                    pruned = store.prune_older_than(prune_after_days)
                    if pruned:
                        logger.info(
                            "pruned %d alert record(s) older than %d days from %s",
                            pruned, prune_after_days, store.path,
                        )
                s = store.stats()
                logger.debug(
                    "alert store at %s: %d total (last 24h: %d, last 7d: %d)",
                    store.path, s["total"], s["last_24h"], s["last_7d"],
                )
                wantlist_items = await load_wantlist(list_id, user_token_client, wantlist_path)
                random.shuffle(wantlist_items)
                stats.wantlist_size = len(wantlist_items)
                logger.debug(
                    "wantlist: %d releases, max_concurrency=%d, stats_gate=%s",
                    len(wantlist_items), max_concurrency, use_stats_gate,
                )

                # Discogs answered an earlier marketplace request with HTTP 429 and a wait that
                # has not passed: a request now would be refused and could lengthen the wait.
                stats.alerts_retry_at = alerts_held_until(store, alerter)
                retry_at = _pending_wait(store, MARKETPLACE_RETRY_AT_KEY)
                if retry_at is not None:
                    stats.marketplace_retry_at = retry_at
                    stats.rate_limit_skipped = len(wantlist_items)
                    wantlist_items = []

                semaphore = asyncio.Semaphore(max_concurrency)
                tasks = [
                    _gated_process_release(
                        semaphore, release, user_token_client, client_anon, currency,
                        country, seller_filters, record_filters,
                        country_whitelist, country_blacklist, alerter, store,
                        use_stats_gate, verbose, stats,
                    )
                    for release in wantlist_items
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for release, result in zip(wantlist_items, results, strict=True):
                    if isinstance(result, Exception):
                        stats.release_errors += 1
                        logger.warning(
                            "release %s (%s) raised %s: %s",
                            release.id, release.display_title, type(result).__name__, result,
                            extra={"release_id": release.id},
                            exc_info=(type(result), result, result.__traceback__)
                            if logger.isEnabledFor(logging.DEBUG) else None,
                        )

        except da_client.DiscogsApiError as exc:
            # Wantlist fetch failed (bad token, rate limit, outage): one clear
            # line, no traceback — nothing was checked this iteration.
            stats.outcome, stats.error = "error", str(exc)
            logger.error("iteration aborted: %s", exc, extra={"status": exc.status})
        except (httpx.NetworkError, httpx.TimeoutException) as exc:
            stats.outcome, stats.error = "error", f"network error: {exc}"
            logger.error("iteration aborted: network error: %s", exc)
        except Exception as exc:
            stats.outcome, stats.error = "error", f"{type(exc).__name__}: {exc}"
            logger.exception("iteration aborted: unexpected %s", type(exc).__name__)
        finally:
            if own_clients:
                if client_anon is not None:
                    await client_anon.aclose()
                if user_token_client is not None:
                    await user_token_client.aclose()

        if user_token_client is not None:
            stats.api_rate_limit_remaining = getattr(user_token_client, "rate_limit_remaining", None)
            stats.api_rate_limit = getattr(user_token_client, "rate_limit", None)
        stats.duration_s = time.time() - start_time

        if stats.looks_cloudflare_blocked():
            logger.warning(
                "Cloudflare returned 403 for %d of %d marketplace scrapes this iteration — bot detection "
                "on this IP (VPN?) is likely; those releases were NOT checked. Consider lowering "
                "runtime.max_concurrency.",
                stats.cloudflare_blocked, stats.scrapes_attempted,
            )
        elif stats.rate_limit_skipped:
            logger.warning(
                "Discogs answered a marketplace request with HTTP 429 (too many requests), so this iteration "
                "made no further marketplace requests: %d of %d releases were NOT checked%s.",
                stats.rate_limit_skipped, stats.wantlist_size, stats._retry_note(),
            )
        elif stats.scrapes_attempted > 0 and stats.scrapes_ok == 0:
            logger.warning(
                "all %d marketplace scrapes failed this iteration, so no listings were checked (%s)",
                stats.scrapes_attempted, stats._fmt(stats.scrapes_failed),
            )
        logger.log(
            logging.INFO if stats.outcome == "ok" else logging.ERROR,
            "%s", stats.summary(), extra={"iteration": stats.as_dict()},
        )
        return stats
