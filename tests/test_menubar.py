"""Tests for `discogs_alert.menubar.MenubarController`.

We don't drive the rumps GUI here — that requires AppKit and is hard to
exercise in CI. We test only the controller (config translation, status
formatting, lifecycle) which is rumps-free.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import discogs_alert
from discogs_alert import (
    config as da_config,
    heartbeat as da_heartbeat,
    loop as da_loop,
    menubar as da_menubar,
    state as da_state,
)


@pytest.fixture(autouse=True)
def _files_under_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the default state DB and heartbeat file into the test's own folder, so no test
    reads or writes the files of a real install in the home folder.
    """

    monkeypatch.setattr(da_state, "DEFAULT_STATE_PATH", tmp_path / "state.db")
    monkeypatch.setattr(da_heartbeat, "DEFAULT_HEARTBEAT_PATH", tmp_path / "last_run.json")


def _minimal_config(**overrides) -> da_config.Config:
    """Build a Config with the bare minimum for the controller to be useful."""

    base = {
        "discogs_token": "TOK",
    }
    base.update(overrides)
    # Pydantic accepts a dict; nested keys via the env-var path are exercised
    # in test_config.py. Here we just want a valid Config instance.
    return da_config.Config.model_validate(base)


def test_status_title_default():
    ctl = da_menubar.MenubarController(_minimal_config())
    # No error → the icon alone, with no text beside it.
    assert ctl.status_title() is None


def test_status_title_with_error():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.checking = True
    ctl.last_error = "boom"
    assert ctl.status_title() == "⚠️"


def test_status_title_hides_an_old_error_while_paused():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.last_error = "boom"
    assert ctl.status_title() is None
    assert ctl.error_str() == "⚠️ boom"  # the menu still says what went wrong


def test_menu_bar_icon_ships_inside_the_package():
    # rumps raises at launch when the file is missing, so the wheel and the .app must both carry it.
    assert da_menubar.MENU_BAR_ICON.read_bytes().startswith(b"%PDF")
    assert da_menubar.MENU_BAR_ICON.is_relative_to(Path(discogs_alert.__file__).parent)


def test_last_check_str_never():
    ctl = da_menubar.MenubarController(_minimal_config())
    assert ctl.last_check_str() == "Last check: never"


def test_last_check_str_after_check():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.last_check_at = datetime.now().replace(hour=12, minute=34, second=56)
    assert ctl.last_check_str() == "Last check: 12:34:56"


def test_last_check_str_names_the_date_of_a_check_on_an_earlier_day():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.last_check_at = datetime(2026, 5, 9, 12, 34, 56)
    assert ctl.last_check_str() == "Last check: 9 May 12:34"


def _write_heartbeat(tmp_path: Path, stats: da_loop.IterationStats, written_at: datetime) -> None:
    payload = da_heartbeat.build_heartbeat(stats, alerter="NTFY", interval_seconds=60, now=written_at.timestamp())
    da_heartbeat.write_heartbeat(tmp_path / "last_run.json", payload)


def test_restore_last_run_reads_the_last_check_and_the_alert_counts(tmp_path: Path):
    # A relaunched app showed "Last check: never" and no alerts until its first check ended.
    checked_at = datetime.now().replace(hour=9, minute=8, second=7, microsecond=0)
    _write_heartbeat(tmp_path, da_loop.IterationStats(scrapes_attempted=5, scrapes_ok=5), checked_at)
    with da_state.AlertStore(tmp_path / "state.db") as store:
        store.mark_seen(11, 1, "Now For Sale: A", "https://www.discogs.com/sell/item/11")
        store.mark_seen(22, 2, "Now For Sale: B", "https://www.discogs.com/sell/item/22")

    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.restore_last_run()

    assert ctl.last_check_str() == "Last check: 09:08:07"
    assert ctl.alerts_str() == "Alerts (24h): 2 / total: 2"
    assert ctl.error_str() is None


def test_restore_last_run_reads_the_problem_of_the_last_check(tmp_path: Path):
    _write_heartbeat(tmp_path, da_loop.IterationStats(scrapes_attempted=334), datetime.now())
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.restore_last_run()
    assert ctl.error_str() == "⚠️ all 334 marketplace scrapes failed"

    _write_heartbeat(tmp_path, da_loop.IterationStats(outcome="error", error="HTTP 401"), datetime.now())
    ctl.restore_last_run()
    assert ctl.error_str() == "⚠️ HTTP 401"


def test_menu_says_when_alerts_are_on_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The checks work, so this is a plain line in the menu and no warning sign in the menu bar.
    stats = da_loop.IterationStats(scrapes_attempted=5, scrapes_ok=5, alerts_held=21)
    stats.alerts_retry_at = datetime.now().timestamp() + 3600
    _write_heartbeat(tmp_path, stats, datetime.now())
    monkeypatch.setattr(da_menubar, "rumps", _fake_rumps())
    app = da_menubar.MenubarApp(_minimal_config())
    app.controller.checking = True

    titles = [item.title for item in app.app.menu if item is not None]
    assert any(title.startswith("Notification limit reached: 21 alerts wait until ") for title in titles)
    assert app.controller.error_str() is None and app.controller.status_title() is None

    # The line goes once the time the alert service named has passed, without a further check.
    app.controller._last_stats.alerts_retry_at = datetime.now().timestamp() - 1
    assert app.controller.notice_str() is None


def test_failing_alerts_show_as_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stats = da_loop.IterationStats(scrapes_attempted=5, scrapes_ok=5, alerts_failed=3, alerts_held=7)
    stats.alert_failure_streak = da_loop.MAX_ALERT_FAILURES_IN_A_ROW
    _write_heartbeat(tmp_path, stats, datetime.now())
    monkeypatch.setattr(da_menubar, "rumps", _fake_rumps())
    app = da_menubar.MenubarApp(_minimal_config())
    app.controller.checking = True

    assert app.controller.error_str() == "⚠️ Alerts are failing: 3 sends failed, 7 alerts wait for the next check"
    assert app.controller.status_title() == "⚠️"
    assert app.controller.notice_str() is None


def test_restore_last_run_without_files_leaves_the_defaults(tmp_path: Path):
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.restore_last_run()
    assert ctl.last_check_str() == "Last check: never"
    assert ctl.alerts_str() == "Alerts (24h): 0 / total: 0"
    assert not (tmp_path / "state.db").exists()  # reading the counts must not create the store


def test_restore_last_run_survives_a_damaged_heartbeat(tmp_path: Path):
    (tmp_path / "last_run.json").write_text('{"written_at_ts": "not a number", "iteration": {"scrapes_ok": []}}')
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.restore_last_run()
    assert ctl.last_check_str() == "Last check: never"


def test_alerts_str():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.last_alerts_24h = 3
    ctl.last_alerts_total = 17
    assert ctl.alerts_str() == "Alerts (24h): 3 / total: 17"


def test_error_str_none_when_no_error():
    ctl = da_menubar.MenubarController(_minimal_config())
    assert ctl.error_str() is None


def test_error_str_includes_warning_glyph():
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.last_error = "ConnectionError"
    assert ctl.error_str() == "⚠️ ConnectionError"


# -- _build_loop_kwargs ---------------------------------------------------


def test_build_loop_kwargs_pushbullet():
    cfg = da_config.Config.model_validate(
        {
            "discogs_token": "TOK",
            "alerter": {"type": "PUSHBULLET", "pushbullet": {"token": "PB"}},
            "wantlist": {"list_id": 42},
        }
    )
    ctl = da_menubar.MenubarController(cfg)
    kw = ctl._build_loop_kwargs()
    assert kw["alerter_type"] == "PUSHBULLET"
    assert kw["alerter_kwargs"] == {"pushbullet_token": "PB"}
    assert kw["list_id"] == 42


def test_build_loop_kwargs_telegram():
    cfg = da_config.Config.model_validate(
        {
            "discogs_token": "TOK",
            "alerter": {
                "type": "TELEGRAM",
                "telegram": {"token": "TG", "chat_id": "42"},
            },
        }
    )
    ctl = da_menubar.MenubarController(cfg)
    kw = ctl._build_loop_kwargs()
    assert kw["alerter_type"] == "TELEGRAM"
    assert kw["alerter_kwargs"] == {"telegram_token": "TG", "telegram_chat_id": "42"}


def test_build_loop_kwargs_ntfy():
    cfg = da_config.Config.model_validate(
        {
            "discogs_token": "TOK",
            "alerter": {
                "type": "NTFY",
                "ntfy": {"topic": "t", "server": "https://ntfy.sh", "token": None},
            },
        }
    )
    ctl = da_menubar.MenubarController(cfg)
    kw = ctl._build_loop_kwargs()
    assert kw["alerter_type"] == "NTFY"
    assert kw["alerter_kwargs"] == {
        "ntfy_topic": "t",
        "ntfy_server": "https://ntfy.sh",
        "ntfy_token": None,
    }


def test_build_loop_kwargs_propagates_runtime_settings():
    cfg = da_config.Config.model_validate(
        {
            "discogs_token": "TOK",
            "runtime": {
                "max_concurrency": 12,
                "prune_after_days": 30,
                "stats_gate": False,
                "verbose": True,
            },
        }
    )
    kw = da_menubar.MenubarController(cfg)._build_loop_kwargs()
    assert kw["max_concurrency"] == 12
    assert kw["prune_after_days"] == 30
    assert kw["use_stats_gate"] is False
    assert kw["verbose"] is True


def test_build_loop_kwargs_country_filters():
    cfg = da_config.Config.model_validate(
        {
            "discogs_token": "TOK",
            "country_filters": {"whitelist": ["DE"], "blacklist": ["UK", "US"]},
        }
    )
    kw = da_menubar.MenubarController(cfg)._build_loop_kwargs()
    assert kw["country_whitelist"] == {"Germany"}
    assert kw["country_blacklist"] == {"United Kingdom", "United States"}


def test_stop_idempotent_before_start():
    """``stop()`` should be safe to call without ``start()`` ever happening
    (the user might quit the app before the worker thread has started).
    """

    da_menubar.MenubarController(_minimal_config()).stop()  # no raise


def test_start_only_spawns_one_thread(monkeypatch: pytest.MonkeyPatch):
    """Calling ``start()`` twice doesn't spawn a second loop thread."""

    threads: list = []

    class FakeThread:
        def __init__(self, target, name, daemon):
            self.target = target
            self.name = name
            self.daemon = daemon
            threads.append(self)

        def start(self):
            pass

    monkeypatch.setattr("threading.Thread", FakeThread)
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.start()
    ctl.start()
    assert len(threads) == 1


# -- starting and pausing the checks ---------------------------------------


class _FakeDiscogsClient:
    """Stands in for both Discogs clients, which the worker opens at start and closes at the end."""

    def __init__(self, *_args, **_kwargs):
        pass

    async def aclose(self):
        pass


class _Worker:
    """Runs a controller's worker loop on the test's event loop, with checks that never
    touch the network: each check records that it started, then waits until the test
    releases it or pausing cancels it.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ctl: da_menubar.MenubarController):
        self.ctl = ctl
        self.started = 0
        self.finished = 0
        self.cancelled = 0
        self.release = asyncio.Event()
        monkeypatch.setattr(da_menubar.da_client, "UserTokenClient", _FakeDiscogsClient)
        monkeypatch.setattr(da_menubar.da_client, "AnonClient", _FakeDiscogsClient)
        monkeypatch.setattr(ctl, "_run_one_iteration", self._check)
        self.task = asyncio.ensure_future(ctl._loop_forever())

    async def _check(self, _user_token_client, _anon_client):
        self.started += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.finished += 1

    async def until(self, condition) -> None:
        """Let the worker run until `condition()` holds; fail the test if it never does."""

        for _ in range(200):
            if condition():
                return
            await asyncio.sleep(0)
        raise AssertionError("the worker never reached the expected state")

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    async def shut_down(self) -> None:
        self.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await self.task


async def test_app_stays_paused_until_the_user_starts_checking(monkeypatch: pytest.MonkeyPatch):
    # A config file alone must not start the checks.
    ctl = da_menubar.MenubarController(_minimal_config())
    ctl.restore_checking()
    worker = _Worker(monkeypatch, ctl)
    await worker.settle()

    assert worker.started == 0
    assert ctl.state_str() == "Paused"
    assert ctl.toggle_title() == "Start checking"
    await worker.shut_down()


async def test_start_checking_runs_a_check_at_once_and_schedules_the_next(monkeypatch: pytest.MonkeyPatch):
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)
    await worker.settle()

    ctl.set_checking(True)
    await worker.until(lambda: worker.started == 1)
    assert ctl.state_str() == "Checking Discogs now…"
    assert ctl.toggle_title() == "Pause checking"

    worker.release.set()
    await worker.until(lambda: worker.finished == 1 and not ctl.check_running)
    await worker.until(lambda: ctl.next_check_at is not None)
    assert ctl.state_str().startswith("Next check: ")
    assert worker.started == 1  # the next check waits for the interval
    await worker.shut_down()


async def test_pause_checking_cancels_the_check_in_progress(monkeypatch: pytest.MonkeyPatch):
    # A check of a large wantlist runs for minutes, so pausing must not wait for its end.
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)
    ctl.set_checking(True)
    await worker.until(lambda: worker.started == 1)

    ctl.set_checking(False)
    await worker.until(lambda: worker.cancelled == 1 and not ctl.check_running)
    await worker.settle()

    assert worker.finished == 0 and worker.started == 1
    assert ctl.state_str() == "Paused"
    assert not worker.task.done()  # the worker keeps running, ready to start again
    await worker.shut_down()


async def test_check_now_while_paused_runs_one_check_and_stays_paused(monkeypatch: pytest.MonkeyPatch):
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)
    worker.release.set()
    await worker.settle()

    assert ctl.check_now() is True
    await worker.until(lambda: worker.finished == 1)
    await worker.settle()

    assert worker.started == 1
    assert ctl.checking is False and ctl.state_str() == "Paused"
    await worker.shut_down()


async def test_check_now_during_a_check_does_not_queue_a_second_one(monkeypatch: pytest.MonkeyPatch):
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)
    await worker.settle()
    ctl.check_now()
    await worker.until(lambda: worker.started == 1)

    assert ctl.check_now() is True
    worker.release.set()
    await worker.until(lambda: worker.finished == 1)
    await worker.settle()

    assert worker.started == 1
    await worker.shut_down()


async def test_failed_check_is_reported_and_the_worker_keeps_running(monkeypatch: pytest.MonkeyPatch):
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)

    async def failing_check(_user_token_client, _anon_client):
        raise RuntimeError("boom")

    monkeypatch.setattr(ctl, "_run_one_iteration", failing_check)
    await worker.settle()
    ctl.check_now()
    await worker.until(lambda: ctl.last_error is not None)
    await worker.settle()

    assert ctl.error_str() == "⚠️ RuntimeError('boom')"
    assert not worker.task.done() and not ctl.check_running
    await worker.shut_down()


async def test_shutting_the_worker_down_ends_the_check_in_progress(monkeypatch: pytest.MonkeyPatch):
    ctl = da_menubar.MenubarController(_minimal_config())
    worker = _Worker(monkeypatch, ctl)
    ctl.set_checking(True)
    await worker.until(lambda: worker.started == 1)

    await worker.shut_down()
    assert worker.cancelled == 1 and not ctl.check_running


def test_checking_choice_survives_a_relaunch():
    first = da_menubar.MenubarController(_minimal_config())
    first.restore_checking()
    assert first.checking is False  # nothing stored at the first launch

    first.set_checking(True)
    relaunched = da_menubar.MenubarController(_minimal_config())
    relaunched.restore_checking()
    assert relaunched.checking is True

    relaunched.set_checking(False)
    again = da_menubar.MenubarController(_minimal_config())
    again.restore_checking()
    assert again.checking is False


def test_menu_offers_to_start_or_pause_checking(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(da_menubar, "rumps", _fake_rumps())
    app = da_menubar.MenubarApp(_minimal_config())

    def titles():
        return [item.title for item in app.app.menu if item is not None]

    assert titles()[0] == "Paused"
    assert "Start checking" in titles() and "Pause checking" not in titles()

    toggle = next(item for item in app.app.menu if item is not None and item.title == "Start checking")
    toggle.callback(toggle)
    assert app.controller.checking is True
    assert "Pause checking" in titles() and "Start checking" not in titles()


# -- module-level guard rails ---------------------------------------------


async def test_check_now_returns_false_before_worker_starts():
    """Calling check_now() before the worker thread has set up its asyncio
    loop must NOT crash; it returns False so the UI can show "not ready".
    """

    ctl = da_menubar.MenubarController(_minimal_config())
    assert ctl.check_now() is False


async def test_check_now_wakes_the_loop_sleep():
    """The 'kick' has to actually wake the asyncio.sleep gating the next
    iteration. Wire up a controller, install a fake event/loop, and verify
    that check_now() schedules `_tick_event.set` on the right loop.
    """

    import asyncio

    ctl = da_menubar.MenubarController(_minimal_config())

    # Stand in for the worker thread's loop: install a real running loop
    # plus a real asyncio.Event tied to it. Then call check_now() and
    # confirm the event becomes set.
    ctl._asyncio_loop = asyncio.get_running_loop()
    ctl._tick_event = asyncio.Event()
    assert not ctl._tick_event.is_set()

    assert ctl.check_now() is True
    # Yield once — call_soon_threadsafe schedules; we need to let the loop
    # actually run the callback.
    await asyncio.sleep(0)
    assert ctl._tick_event.is_set()


def test_module_imports_without_rumps_installed():
    """Importing ``discogs_alert.menubar`` must not require rumps. The error
    only fires when ``MenubarApp`` is actually constructed.
    """

    # The fact that the import at the top of this test file succeeded
    # (or that we can reference the module here) is the assertion.
    assert da_menubar.MenubarController is not None


def test_open_path_uses_the_macos_open_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    calls: list = []
    monkeypatch.setattr(da_menubar.subprocess, "run", lambda args, check: calls.append((args, check)))
    da_menubar._open_path(tmp_path)
    assert calls == [(["/usr/bin/open", str(tmp_path)], False)]


class _FakeMenu(list):
    """Stands in for the rumps menu: `clear` empties it and `add` appends one item."""

    add = list.append


class _FakeRumpsApp:
    def __init__(self, name, **kwargs):
        self.kwargs = kwargs
        self.title = kwargs.get("title")
        self._menu = _FakeMenu()

    @property
    def menu(self):
        return self._menu

    @menu.setter
    def menu(self, items):
        self._menu = _FakeMenu(items)


def _fake_rumps() -> SimpleNamespace:
    return SimpleNamespace(
        App=_FakeRumpsApp,
        MenuItem=lambda title, callback=None, key=None: SimpleNamespace(title=title, callback=callback),
        Timer=lambda callback, interval: SimpleNamespace(start=lambda: None),
        quit_application=lambda sender=None: None,
    )


def test_menu_keeps_its_quit_item_after_a_refresh(monkeypatch: pytest.MonkeyPatch):
    # rumps adds its own quit item only once, at launch, and every refresh clears the whole menu.
    fake = _fake_rumps()
    monkeypatch.setattr(da_menubar, "rumps", fake)
    app = da_menubar.MenubarApp(_minimal_config())

    for _ in range(2):
        app._refresh_menu(None)
        quit_items = [item for item in app.app.menu if item is not None and item.title == "Quit discogs alert"]
        assert len(quit_items) == 1
        assert quit_items[0] is app.app.menu[-1]
        assert quit_items[0].callback is fake.quit_application

    # The app supplies the only quit item, so rumps must not add a second one at launch.
    assert app.app.kwargs["quit_button"] is None


def test_menu_ends_with_version_update_check_and_quit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(da_menubar, "rumps", _fake_rumps())
    app = da_menubar.MenubarApp(_minimal_config())

    app._refresh_menu(None)
    separator, version_item, update_item, quit_item = app.app.menu[-4:]
    assert separator is None
    assert version_item.title == f"Version {discogs_alert.__version__}"
    # rumps greys out an item that has no callback, so the line cannot be clicked.
    assert version_item.callback is None
    assert update_item.title == "Check for updates…"
    assert quit_item.title == "Quit discogs alert"


def test_menu_names_discogs_in_the_marketplace_check(monkeypatch: pytest.MonkeyPatch):
    # "Check now" beside "Check for updates…" did not say what it checks.
    monkeypatch.setattr(da_menubar, "rumps", _fake_rumps())
    app = da_menubar.MenubarApp(_minimal_config())

    titles = [item.title for item in app.app.menu if item is not None]
    assert "Check Discogs now" in titles
    assert not any(title.startswith("Reveal") for title in titles)


def test_bundle_and_notifications_share_one_app_name():
    # `setup_app.py` runs py2app on import, so read the name from its source.
    source = (Path(__file__).parent.parent / "setup_app.py").read_text(encoding="utf-8")
    assert f'APP_NAME = "{da_menubar.APP_NAME}"' in source
