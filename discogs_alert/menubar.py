"""macOS menu-bar app for ``discogs_alert``.

Wraps the async loop in a ``rumps.App`` shell, so the user can see status,
trigger a one-shot check, and open their config file from a menu
in the system status bar instead of a terminal.

This module is **macOS-only** because ``rumps`` imports AppKit. It's
intentionally an optional install — ``pip install discogs_alert[menubar]``
pulls in ``rumps``; without that, importing this module raises a clear
error rather than failing somewhere deeper.

For "always-on" notifications when the Mac is asleep or you're away from
the computer, the menu-bar app is **not** the right tool — see
``docs/deployment.md`` for the recommended launchd setup that uses
the same ``config.toml`` and runs as a system daemon.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

import discogs_alert
from discogs_alert import (
    _sparkle,
    alert as da_alert,
    client as da_client,
    config as da_config,
    entities as da_entities,
    heartbeat as da_heartbeat,
    loop as da_loop,
    outage as da_outage,
    state as da_state,
)
from discogs_alert.util import (
    constants as dac,
    currency as da_currency,
    logging as da_logging,
    system as da_system,
)

logger = logging.getLogger(__name__)

# The name macOS shows for the app: the bundle name in `setup_app.py` and the title of its notifications.
APP_NAME = "discogs alert"
# rumps creates `~/Library/Application Support/<name>` from the name it is given and shows the name
# nowhere else, so the folder keeps the package name.
_RUMPS_NAME = "discogs_alert"

# Title of the menu item that quits the app.
QUIT_TITLE = f"Quit {APP_NAME}"

# Title of the menu item that checks the marketplace at once. It names Discogs so that it cannot
# be mistaken for "Check for updates…", which looks for a new version of the app.
CHECK_NOW_TITLE = "Check Discogs now"

# Titles of the menu item that turns the scheduled checks on and off.
START_CHECKING_TITLE = "Start checking"
PAUSE_CHECKING_TITLE = "Pause checking"

# Key in the alert store's metadata that holds the user's last choice between checking ("1")
# and paused ("0"), so the choice survives a relaunch and an update.
CHECKING_KEY = "menubar_checking"

# Greyed-out menu line that names the running version.
VERSION_TITLE = f"Version {discogs_alert.__version__}"
# The menu-bar icon: a template image, which macOS recolours for light and dark menu bars.
# `make icons` renders it from `macos/MenuBarIcon.svg`. The path starts at the package, not at this
# file: py2app copies this module out of the package to run it as the main script of the .app.
MENU_BAR_ICON = Path(discogs_alert.__file__).parent / "resources" / "MenuBarIcon.pdf"


# rumps is a hard requirement for actually running the app, but we want
# importing this module on a non-Mac box (e.g. for testing or for simply
# running `python -c "import discogs_alert"`) to not blow up. The import is
# delayed until `_require_rumps()` is called.
try:
    import rumps  # type: ignore
except ImportError:  # pragma: no cover — exercised on Linux CI
    rumps = None


class MenubarController:
    """The data-and-behaviour part of the menu-bar app.

    Decoupled from ``rumps`` so the loop wiring, status string formatting,
    and config-reading paths can be unit-tested without an AppKit display.
    The real ``rumps.App`` (in ``MenubarApp`` below) just calls into this.
    """

    def __init__(self, cfg: da_config.Config):
        self.cfg = cfg
        self._loop_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        # Reference to the worker thread's asyncio event loop, set when the
        # worker starts. Used by `check_now()` to wake the sleep that's
        # gating the next iteration.
        self._asyncio_loop: asyncio.AbstractEventLoop | None = None
        self._tick_event: asyncio.Event | None = None
        # Whether the scheduled checks run. A config file alone does not start them: the app
        # stays paused until the user chooses "Start checking", and `restore_checking` reads
        # that choice back at the next launch.
        self.checking = False
        # True while a check is in progress, and the time the next scheduled check starts.
        self.check_running = False
        self.next_check_at: datetime | None = None
        # Set by "Check Discogs now": one check is due even while the app is paused.
        self._check_once = False
        # The check in progress, so that pausing can cancel it. Touched only on the worker's loop.
        self._iteration_task: asyncio.Future | None = None
        # Latest status, updated after every iteration.
        self.last_check_at: datetime | None = None
        self.last_alerts_24h: int = 0
        self.last_alerts_total: int = 0
        self.last_error: str | None = None
        # The last check's counts, for the line that says until when alerts are on hold.
        self._last_stats: da_loop.IterationStats | None = None

    # ---- status formatting --------------------------------------------

    def status_title(self) -> str | None:
        """The text shown beside the menu-bar icon: a warning sign after a failed check, otherwise none."""

        if self.last_error is None or not (self.checking or self.check_running):
            return None
        return "⚠️"

    def state_str(self) -> str:
        """What the app is doing at the moment, as the menu's first line."""

        with self._lock:
            if self.check_running:
                return "Checking Discogs now…"
            if not self.checking:
                return "Paused"
            if self.next_check_at is not None:
                return f"Next check: {self.next_check_at.strftime('%H:%M:%S')}"
        return "Starting…"

    def toggle_title(self) -> str:
        return PAUSE_CHECKING_TITLE if self.checking else START_CHECKING_TITLE

    def last_check_str(self) -> str:
        if self.last_check_at is None:
            return "Last check: never"
        if self.last_check_at.date() == datetime.now().date():
            return f"Last check: {self.last_check_at.strftime('%H:%M:%S')}"
        # A check restored from an earlier day needs its date to be readable.
        return f"Last check: {self.last_check_at.day} {self.last_check_at.strftime('%b %H:%M')}"

    def alerts_str(self) -> str:
        return f"Alerts (24h): {self.last_alerts_24h} / total: {self.last_alerts_total}"

    def error_str(self) -> str | None:
        return None if self.last_error is None else f"⚠️ {self.last_error}"

    def notice_str(self) -> str | None:
        """Until when alerts are on hold because the alert service's message limit is
        reached, or None. Not an error: checking works and the alerts go out afterwards.
        """

        return None if self._last_stats is None else self._last_stats.alert_hold()

    # ---- status from earlier runs ---------------------------------------

    def restore_last_run(self) -> None:
        """Fill the status lines from what earlier runs left on disk: the
        heartbeat file gives the time and the result of the last check, and the
        alert store gives the alert counts. The menu otherwise says "never" and
        "0" from launch until the first check ends, which takes minutes on a
        large wantlist. Never raises: a damaged file must not stop the app.
        """

        try:
            heartbeat = da_heartbeat.read_heartbeat(da_heartbeat.path_for_config(self.cfg))
            if heartbeat is not None:
                stats = da_loop.IterationStats.from_dict(heartbeat.get("iteration") or {})
                checked_at = datetime.fromtimestamp(float(heartbeat["written_at_ts"]))
                problem = stats.problem() or stats.shortfall() or stats.alert_failure()
                with self._lock:
                    self.last_check_at = checked_at
                    self.last_error = problem
                    self._last_stats = stats
        except Exception:
            logger.warning("could not restore the last check from the heartbeat file", exc_info=True)
        self._read_alert_counts()

    def _state_path(self) -> Path:
        return Path(self.cfg.runtime.state_path) if self.cfg.runtime.state_path else da_state.DEFAULT_STATE_PATH

    def restore_checking(self) -> None:
        """Read back whether the user left the app checking or paused. Paused when
        nothing is stored, which is the case at the first launch.
        """

        path = self._state_path()
        if not path.exists():
            return
        try:
            with da_state.AlertStore(path) as store:
                saved = store.get_meta(CHECKING_KEY)
        except Exception:
            logger.exception("failed to read the saved checking choice")
            return
        with self._lock:
            self.checking = saved == "1"

    def _save_checking(self, enabled: bool) -> None:
        try:
            with da_state.AlertStore(self._state_path()) as store:
                store.set_meta(CHECKING_KEY, "1" if enabled else "0")
        except Exception:
            logger.exception("failed to save the checking choice")

    def _read_alert_counts(self) -> None:
        """Read the alert counts from the alert store, if an earlier run made one."""

        path = self._state_path()
        if not path.exists():
            return
        try:
            with da_state.AlertStore(path) as store:
                counts = store.stats()
        except Exception:
            logger.exception("failed to read alert store stats")
            return
        with self._lock:
            self.last_alerts_24h = counts["last_24h"]
            self.last_alerts_total = counts["total"]

    # ---- loop integration ---------------------------------------------

    def _build_loop_kwargs(self) -> dict:
        """Translate the pydantic Config into the kwargs that ``loop.loop`` accepts.

        Mirrors the shape ``__main__.main`` uses. Kept here (not on the
        Config class) so changes to ``loop.loop``'s signature don't bleed
        into the schema.
        """

        cfg = self.cfg
        alerter_kwargs: dict = {}
        if cfg.alerter.type.upper() == "PUSHBULLET":
            alerter_kwargs = {"pushbullet_token": cfg.alerter.pushbullet.token}
        elif cfg.alerter.type.upper() == "TELEGRAM":
            alerter_kwargs = {
                "telegram_token": cfg.alerter.telegram.token,
                "telegram_chat_id": cfg.alerter.telegram.chat_id,
            }
        elif cfg.alerter.type.upper() == "NTFY":
            alerter_kwargs = {
                "ntfy_topic": cfg.alerter.ntfy.topic,
                "ntfy_server": cfg.alerter.ntfy.server,
                "ntfy_token": cfg.alerter.ntfy.token,
            }
        elif cfg.alerter.type.upper() == "GMAIL":
            alerter_kwargs = {
                "gmail_user": cfg.alerter.gmail.user,
                "gmail_app_password": cfg.alerter.gmail.app_password,
                "gmail_to": cfg.alerter.gmail.to,
            }
        return dict(
            discogs_token=cfg.discogs_token,
            list_id=cfg.wantlist.list_id,
            wantlist_path=cfg.wantlist.path,
            user_agent=cfg.user_agent,
            country=cfg.country,
            currency=cfg.currency,
            seller_filters=da_entities.SellerFilters(
                min_seller_rating=cfg.seller.min_rating,
                min_seller_sales=cfg.seller.min_sales,
            ),
            record_filters=da_entities.RecordFilters(
                min_media_condition=da_entities.CONDITION[cfg.record.min_media_condition],
                min_sleeve_condition=da_entities.CONDITION[cfg.record.min_sleeve_condition],
            ),
            country_whitelist=set(dac.COUNTRIES[c] for c in cfg.country_filters.whitelist),
            country_blacklist=set(dac.COUNTRIES[c] for c in cfg.country_filters.blacklist),
            alerter_type=cfg.alerter.type.upper(),
            alerter_kwargs=alerter_kwargs,
            state_path=cfg.runtime.state_path,
            use_stats_gate=cfg.runtime.stats_gate,
            max_concurrency=cfg.runtime.max_concurrency,
            prune_after_days=cfg.runtime.prune_after_days,
            verbose=cfg.runtime.verbose,
        )

    def _outage_alerter(self) -> da_alert.Alerter | None:
        """The alerter the outage notifications go through, or None when the
        configuration cannot build one.
        """

        kwargs = self._build_loop_kwargs()
        try:
            return da_alert.get_alerter(kwargs["alerter_type"], kwargs["alerter_kwargs"])
        except Exception as exc:
            logger.warning("outage notifications are off: %s", exc)
            return None

    async def _run_one_iteration(  # pragma: no cover — needs a real Discogs token + network
        self,
        user_token_client: da_client.UserTokenClient,
        anon_client: da_client.AnonClient,
    ) -> None:
        stats = await da_loop.loop(
            **self._build_loop_kwargs(),
            user_token_client=user_token_client,
            client_anon=anon_client,
        )
        da_heartbeat.write_for_config(self.cfg, stats)
        da_outage.check_for_config(self.cfg, stats, self._outage_alerter())
        with self._lock:
            self.last_check_at = datetime.now()
            self.last_error = stats.problem() or stats.shortfall() or stats.alert_failure()
            self._last_stats = stats
        self._read_alert_counts()

    async def _loop_forever(self) -> None:
        """The async main loop the worker thread runs.

        Each turn runs one check if one is due, then waits. A check is due
        while the app is checking, and once after "Check Discogs now". The wait
        ends when the interval expires (only while checking) or when the
        AppKit thread sets ``self._tick_event``: "Check Discogs now", "Start
        checking" and "Pause checking" all do.
        """

        interval_seconds = max(1, int(3600 / self.cfg.frequency))
        # Save loop + event so the AppKit thread can poke us mid-sleep.
        self._asyncio_loop = asyncio.get_running_loop()
        self._tick_event = asyncio.Event()
        user_token_client = da_client.UserTokenClient(
            self.cfg.user_agent, self.cfg.discogs_token
        )
        anon_client = da_client.AnonClient(self.cfg.user_agent)
        try:
            while not self._stop_event.is_set():
                if self._claim_due_check():
                    await self._run_cancellable_iteration(user_token_client, anon_client)
                await self._wait_for_next_check(interval_seconds)
        finally:
            await anon_client.aclose()
            await user_token_client.aclose()

    def _claim_due_check(self) -> bool:
        """Whether a check is due now. Uses up a "Check Discogs now" request."""

        with self._lock:
            due = self.checking or self._check_once
            self._check_once = False
        return due

    async def _run_cancellable_iteration(
        self,
        user_token_client: da_client.UserTokenClient,
        anon_client: da_client.AnonClient,
    ) -> None:
        """Run one check as a task of its own, so that "Pause checking" can cancel
        it: a check of a large wantlist runs for minutes.
        """

        task = asyncio.ensure_future(self._run_one_iteration(user_token_client, anon_client))
        self._iteration_task = task
        with self._lock:
            self.check_running = True
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the worker itself is shutting down
            logger.info("check stopped: checking was paused")
        except Exception as exc:
            logger.exception("iteration failed")
            with self._lock:
                self.last_error = repr(exc)
        finally:
            self._iteration_task = None
            with self._lock:
                self.check_running = False

    async def _wait_for_next_check(self, interval_seconds: int) -> None:
        """Sleep until the next scheduled check, or without a time limit while
        paused. Setting ``self._tick_event`` from another thread ends the sleep.
        """

        if self._tick_event is None:  # set by `_loop_forever` before the first wait
            return
        with self._lock:
            checking = self.checking
            self.next_check_at = datetime.fromtimestamp(time.time() + interval_seconds) if checking else None
        try:
            await asyncio.wait_for(self._tick_event.wait(), timeout=interval_seconds if checking else None)
        except TimeoutError:
            pass
        self._tick_event.clear()

    def check_now(self) -> bool:
        """Threadsafe: ask the worker thread for one check at once, whether the
        app is checking or paused. Returns True if the request was scheduled or
        a check is already in progress, False if the worker isn't running yet.

        Called from the AppKit (rumps) thread. Delegates to the worker's
        event loop via ``call_soon_threadsafe`` to set the asyncio.Event the
        sleep is waiting on.
        """

        if self._asyncio_loop is None or self._tick_event is None:
            return False
        with self._lock:
            if self.check_running:
                return True
            self._check_once = True
        # `call_soon_threadsafe` is the only safe way to interact with an
        # asyncio loop from another thread.
        self._asyncio_loop.call_soon_threadsafe(self._tick_event.set)
        return True

    def set_checking(self, enabled: bool) -> None:
        """Threadsafe: turn the scheduled checks on or off and remember the
        choice. Turning them on starts a check at once. Turning them off
        cancels the check in progress.
        """

        with self._lock:
            self.checking = enabled
            if not enabled:
                self.next_check_at = None
        self._save_checking(enabled)
        if self._asyncio_loop is not None:
            self._asyncio_loop.call_soon_threadsafe(self._wake_worker, not enabled)

    def _wake_worker(self, cancel_running_check: bool) -> None:
        """Runs on the worker's loop: end its sleep, and cancel the check in progress if asked."""

        if cancel_running_check and self._iteration_task is not None:
            self._iteration_task.cancel()
        if self._tick_event is not None:
            self._tick_event.set()

    def start(self) -> None:
        """Spawn the worker thread that drives the async loop."""

        if self._loop_thread is not None:
            return
        self._loop_thread = threading.Thread(
            target=lambda: asyncio.run(self._loop_forever()),
            name="discogs-alert-loop",
            daemon=True,
        )
        self._loop_thread.start()

    def stop(self) -> None:
        self._stop_event.set()


# ---- the actual rumps app ---------------------------------------------------


def _open_path(path: Path) -> None:
    """Open a file or folder with its default macOS app."""

    # `open` is the macOS launcher; the argument is a path from the config, not typed input.
    subprocess.run(["/usr/bin/open", str(path)], check=False)  # noqa: S603


def _require_rumps():
    if rumps is None:
        raise RuntimeError(
            "discogs_alert.menubar requires `rumps`. Install it with "
            "`pip install discogs_alert[menubar]`."
        )


class MenubarApp:  # pragma: no cover — wired up to AppKit at runtime, not unit-tested
    """The thin ``rumps.App`` that surfaces ``MenubarController`` state."""

    def __init__(self, cfg: da_config.Config):
        _require_rumps()
        self.controller = MenubarController(cfg)
        self.controller.restore_last_run()
        self.controller.restore_checking()
        # `quit_button=None`: rumps adds its own quit item once, at launch, and the refresh below
        # clears the whole menu, so `_menu_items` supplies the quit item on every rebuild.
        self.app = rumps.App(
            _RUMPS_NAME,
            title=self.controller.status_title(),
            icon=str(MENU_BAR_ICON),
            template=True,
            quit_button=None,
        )
        self.app.menu = self._menu_items()
        # Refresh the menu titles every few seconds so stats stay current.
        rumps.Timer(self._refresh_menu, interval=5).start()

    def _menu_items(self) -> list:
        """The menu, rebuilt on every refresh: rumps keys items by their original
        title, so a changed title needs a new item.
        """

        items = [
            rumps.MenuItem(self.controller.state_str(), key=""),
            rumps.MenuItem(self.controller.last_check_str(), key=""),
            rumps.MenuItem(self.controller.alerts_str(), key=""),
        ]
        if (err := self.controller.error_str()) is not None:
            items.append(rumps.MenuItem(err, key=""))
        if (notice := self.controller.notice_str()) is not None:
            items.append(rumps.MenuItem(notice, key=""))
        items += [
            None,
            rumps.MenuItem(CHECK_NOW_TITLE, callback=self._on_check_now),
            rumps.MenuItem(self.controller.toggle_title(), callback=self._on_toggle_checking),
            None,
            rumps.MenuItem("Open config file…", callback=self._on_open_config),
            None,
            # The version sits beside the update check, and both sit away from the marketplace check.
            rumps.MenuItem(VERSION_TITLE, key=""),
            rumps.MenuItem("Check for updates…", callback=self._on_check_for_updates),
            rumps.MenuItem(QUIT_TITLE, callback=rumps.quit_application),
        ]
        return items

    def _refresh_menu(self, _timer):
        self.app.title = self.controller.status_title()
        try:
            self.app.menu.clear()
        except Exception:
            return
        for item in self._menu_items():
            self.app.menu.add(item)

    def _on_check_for_updates(self, _sender):
        if not _sparkle.check_for_updates():
            # Running from source, or built without Sparkle.framework.
            rumps.notification(
                APP_NAME, "", "Updates come with the .app from the Releases page; this copy has no updater."
            )

    def _on_check_now(self, _sender):
        if self.controller.check_now():
            rumps.notification(APP_NAME, "", "Checking Discogs now…")
        else:
            # Worker thread hasn't started its asyncio loop yet — happens
            # only in the brief window between app launch and the first
            # iteration kicking off.
            rumps.notification(APP_NAME, "", "Worker not ready yet; try again in a moment")

    def _on_toggle_checking(self, _sender):
        self.controller.set_checking(not self.controller.checking)
        self._refresh_menu(None)

    def _on_open_config(self, _sender):
        path = da_config.DEFAULT_CONFIG_PATH
        if not path.exists():
            rumps.notification(APP_NAME, "Config file not found", str(path))
            return
        _open_path(path)

    def run(self) -> None:
        self.controller.start()
        # Start Sparkle's auto-updater. No-op when running from source
        # (Sparkle.framework only exists inside the py2app bundle), so this
        # is safe to call unconditionally.
        _sparkle.start_updater()
        self.app.run()


# ---- entry point -----------------------------------------------------------


def main() -> None:
    """Console-script entry point.

    Loads the config from the default path (or ``DA_CONFIG_PATH`` env var),
    starts the controller's worker thread, then hands off to rumps.

    First-launch UX: if no config exists yet, fall back to a tiny
    "configure me" rumps app that points the user at where to put the
    config file and offers to open the parent directory. Better than
    crashing with a pydantic stack trace.
    """

    da_system.restrict_new_files_to_owner()
    da_logging.configure_logging(level="INFO")

    config_path = os.environ.get("DA_CONFIG_PATH")
    resolved = Path(config_path) if config_path else da_config.DEFAULT_CONFIG_PATH

    try:
        cfg = da_config.load_config(path=resolved)
    except (ValidationError, da_config.ConfigFileError) as exc:
        _run_first_launch_app(resolved, exc)
        return

    da_logging.configure_logging(
        level=cfg.runtime.log_level,
        fmt=cfg.runtime.log_format,
        verbose=cfg.runtime.verbose,
        log_file=cfg.runtime.log_file,
        max_bytes=cfg.runtime.log_max_bytes,
        backup_count=cfg.runtime.log_backup_count,
        log_stderr=cfg.runtime.log_stderr,
        secrets=cfg.secret_values(),
    )
    for warning in da_config.config_warnings(cfg, resolved):
        logger.warning("%s", warning)
    if cfg.runtime.currency_cache_dir:
        da_currency.set_cache_dir(cfg.runtime.currency_cache_dir)
    MenubarApp(cfg).run()


def _run_first_launch_app(config_path: Path, exc) -> None:  # pragma: no cover
    """Tiny rumps app shown when the config file is missing or invalid.

    Saves the user from a crash on first launch. Shows the expected config
    path and an "Open folder…" button so they know where to drop a
    ``config.toml``. Logs the underlying validation error to stderr so
    advanced users can see exactly what's missing.
    """

    _require_rumps()
    logger.warning("Config not loadable, entering first-launch mode: %s", exc)

    app = rumps.App(_RUMPS_NAME, title="⚙️", icon=str(MENU_BAR_ICON), template=True, quit_button=QUIT_TITLE)
    app.menu = [
        rumps.MenuItem(f"Configure: {config_path}", key=""),
        None,
        rumps.MenuItem(
            "Open config folder…",
            callback=lambda _s: _open_path(config_path.parent),
        ),
        rumps.MenuItem(
            "Show example config…",
            callback=lambda _s: rumps.notification(
                APP_NAME,
                "Example config",
                "See examples/config.example.toml in the source repo.",
            ),
        ),
        None,
        rumps.MenuItem(VERSION_TITLE, key=""),
    ]
    # Make sure the parent directory exists so the user has somewhere to
    # save the file from their editor.
    config_path.parent.mkdir(parents=True, exist_ok=True)
    app.run()


if __name__ == "__main__":
    main()
