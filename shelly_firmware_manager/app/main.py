"""Entry point: load options, start both web servers, run the check schedule and the
timetable of the Schedules tab (schedules and scheduled installations).

SIGTERM (stop by the Supervisor) and SIGINT shut the app down cleanly with exit
code 0; see main()."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

import aiohttp
import app_options
import manager_core
import schedule
from aiohttp import web
from aiohttp.log import server_logger
from download_server import CappedSite, ParserErrorLog, build_download_app
from manager import Manager
from shelly import plain
from tls import CertificatePins
from web_ui import build_ui_app

VERSION = "3.15.3-rc1"  # must match config.yaml

OPTIONS_FILE = Path("/data/options.json")
UI_PORT = 8099  # Ingress (internal)
DOWNLOAD_PORT = 8098  # Shelly downloads (published via "ports")
# An idle connection to the download server is closed after this time (aiohttp's default is
# about an hour): a LAN client cannot keep many connections open for nothing
DOWNLOAD_KEEPALIVE_S = 30
STARTUP_DELAY_S = 30  # let Home Assistant settle before the first check
# Graceful stop: the Supervisor sends SIGTERM and kills the app after its stop timeout
# (default 10 s). Open UI connections get at most this long to finish, so the whole
# shutdown (cancelling checks/installations, saving the state) stays well inside it.
SHUTDOWN_TIMEOUT_S = 5
# Longest single wait of the scheduler: protects against wall-clock jumps (the
# wait itself uses the monotonic clock) while keeping idle wake-ups rare.
MAX_IDLE_WAIT_S = 3600

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("sfm")
# Requests aiohttp's HTTP parser refuses (both servers): one counted warning per client
# address and 10 minutes instead of an error with traceback per request
server_logger.addFilter(ParserErrorLog())


# Neutral User-Agent: tells the Shelly servers neither app name nor version
USER_AGENT = "Mozilla/5.0"


async def start_site(
    app: web.Application, port: int, keepalive_s: float | None = None, capped: bool = False
) -> web.AppRunner:
    """Start an aiohttp application on all interfaces of the container. keepalive_s: idle
    time after which a connection is closed (None: aiohttp's default). capped: the open
    connections are limited in all and per client address (download_server.CappedSite;
    the download server, reachable from the whole LAN)."""
    # access_log=None: own, concise logging instead of an access log
    extra: dict[str, Any] = {} if keepalive_s is None else {"keepalive_timeout": keepalive_s}
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=SHUTDOWN_TIMEOUT_S, **extra)
    await runner.setup()
    # Binding to all interfaces is required in the container; access is
    # controlled by the middlewares (Ingress IP or file/device checks).
    site = CappedSite(runner, port) if capped else web.TCPSite(runner, "0.0.0.0", port)  # nosec B104  # noqa: S104
    await site.start()
    return runner


def load_options() -> dict[str, Any]:
    """Options written by the Supervisor (validated against config.yaml); since the
    Settings tab stores the options itself, only the hint field of the Configuration tab."""
    options = json.loads(OPTIONS_FILE.read_text())
    if not isinstance(options, dict):
        raise SystemExit(f"{OPTIONS_FILE} does not contain a JSON object")
    return options


async def supervisor_options(session: aiohttp.ClientSession, token: str) -> dict[str, Any] | None:
    """Options the Supervisor keeps for this app (/addons/self/info), also those no longer
    in config.yaml; None if they cannot be read (logged)."""
    try:
        info = await manager_core.supervisor_get(session, token, "/addons/self/info")
        options = (info.get("data") or {}).get("options")
    except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError) as err:
        log.warning("App options not readable from the Supervisor: %s", err or type(err).__name__)
        return None
    return options if isinstance(options, dict) else None


async def load_settings(session: aiohttp.ClientSession, token: str) -> tuple[dict[str, Any], str | None]:
    """The app options and a warning about the settings file for the UI (None if fine):
    settings.json (see app_options.read_settings), else taken over once from the options
    the Supervisor keeps for this app (older versions stored them in the Configuration tab
    of the app page).

    After the take-over the Supervisor's copy is emptied, so the Configuration tab shows only
    its hint. If the Supervisor cannot be read, the defaults apply and nothing is stored, so
    the next start tries again; a save in the Settings tab meanwhile stores the shown values."""
    stored, warning = app_options.read_settings()
    if stored is not None:
        return stored, warning
    kept = await supervisor_options(session, token)
    if kept is None:
        log.warning("Settings not taken over from the app configuration yet – defaults apply until the next start")
        return app_options.with_defaults(load_options()), warning
    options, dropped = app_options.take_over({**load_options(), **kept})
    try:
        app_options.write_settings(options)
    except OSError as err:
        log.error("Settings could not be stored (%s) – the next start tries again", err)
        return options, warning
    log.info("Settings taken over from the app configuration of Home Assistant (now in the Settings tab only)")
    if dropped:
        log.warning("Invalid values left out, defaults apply: %s", ", ".join(dropped))
    try:
        async with session.post(
            f"{manager_core.SUPERVISOR}/addons/self/options",
            headers=manager_core.supervisor_headers(token),
            json={"options": {}},
            timeout=manager_core.SUPERVISOR_TIMEOUT,
        ) as resp:
            resp.raise_for_status()
    except (TimeoutError, aiohttp.ClientError) as err:
        log.warning("Former options could not be removed from the app configuration: %s", err or type(err).__name__)
    return options, warning


async def main() -> None:
    """Load the options, start both servers and run the check schedule."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise SystemExit("SUPERVISOR_TOKEN missing – homeassistant_api must be enabled")
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, trust_env=False) as session:
        options, settings_warning = await load_settings(session, token)
        # Certificate pins for Shelly servers with an in-house CA (see tls.py)
        try:
            pins = CertificatePins(options.get("pinned_certificates", []))
        except ValueError as err:
            raise SystemExit(f"Configuration error: {err}") from None
        mgr = Manager(options, session, token, pins)
        mgr.settings_warning = settings_warning  # damaged or invalid settings file: shown in the UI
        await mgr.read_host_port()   # port of the download server on the host (texts of the UI)
        # Firmware files the store does not list (lost or older state): read back
        # from the disk before the UI lists the store (see FirmwareStore.adopt_files)
        await mgr.adopt_files()
        # Beta versions withdrawn while beta firmware is off, next runs of the schedules
        await mgr.start_timetable()
        runners = [
            await start_site(build_ui_app(mgr, app_version=VERSION), UI_PORT),
            await start_site(build_download_app(mgr), DOWNLOAD_PORT, DOWNLOAD_KEEPALIVE_S, capped=True),
        ]
        # The tags of the stored backups are checked now, after the servers started
        # (the first read of the backup list finishes the check before it answers)
        verifier = asyncio.create_task(mgr.backups.verify_in_background())
        log.info(
            "Firmware Manager for Shelly %s ready – check every %s day(s) at %s (%s), next %s, downloads at %s",
            VERSION,
            mgr.check_days,
            mgr.check_time,
            mgr.tz_name,
            schedule.iso_utc(schedule.next_run(mgr.schedule, time.time(), mgr.tz)),
            # without a user name or password and without control characters (a hand-edited file)
            plain(mgr.download_base_shown) if mgr.download_base_shown else "(not set – installations disabled)",
        )
        if mgr.download_base_issue in ("not_private", "invalid"):
            log.warning("download_base_url is not allowed – installations are disabled (see the notice in the app)")
        for host, pin in sorted(pins.pins.items()):
            log.info("Certificate pinning active for %s (%d fingerprint(s))", host, len(pin.digests))
        # SIGTERM (Supervisor stop) and SIGINT end the app cleanly with exit code 0:
        # the scheduler is cancelled, then both servers are cleaned up, which also
        # cancels running checks and installations (web_ui.cancel_background); their
        # finally blocks save the state, so an interrupted installation is reported as
        # "Unconfirmed" after the next start, never as success.
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await mgr.announce_first_start()   # fresh installation: one HA notification about the import question
        scheduler = asyncio.create_task(run_schedule(mgr))
        timetable = asyncio.create_task(run_timetable(mgr))
        stopper = asyncio.create_task(stop.wait())
        results: tuple[object, ...] = (None, None, None)
        try:
            await asyncio.wait({scheduler, timetable, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            log.info("Stopping – cancelling running work and saving the state")
            for task in (scheduler, timetable, stopper, verifier):
                task.cancel()
            results = await asyncio.gather(scheduler, timetable, stopper, verifier, return_exceptions=True)
            # Both servers in parallel: the stop needs at most one
            # SHUTDOWN_TIMEOUT_S, not one per server – well inside the 10 s of the Supervisor
            await asyncio.gather(*(runner.cleanup() for runner in runners))
            log.info("Stopped")
        # A scheduler that ended with an error is reported (non-zero exit code)
        for result in results[:2]:
            if isinstance(result, Exception):
                raise result


async def run_schedule(mgr: Manager) -> None:
    """Run the automatic check schedule until cancelled."""
    await asyncio.sleep(STARTUP_DELAY_S)
    while True:
        # Sleep until the next scheduled date/time (schedule.py), at most
        # MAX_IDLE_WAIT_S at a time so DST and wall-clock jumps are picked
        # up; schedule_changed (set after every check) wakes it early.
        mgr.schedule_changed.clear()
        if mgr.first_start_open:   # fresh installation: no check before the import question is answered
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(mgr.schedule_changed.wait(), timeout=MAX_IDLE_WAIT_S)
            continue
        due = mgr.scan_due_in(time.time())
        if due > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(mgr.schedule_changed.wait(), timeout=min(due, MAX_IDLE_WAIT_S))
            continue
        # The attempt is recorded when it is due; a check that cannot start
        # (other work running) is cancelled and logged, not repeated
        await mgr.scan(automatic=True)



async def run_timetable(mgr: Manager) -> None:
    """Start the schedules and scheduled installations at their time until cancelled
    (each job runs as its own task, see Schedules.start_due); running jobs are
    cancelled with it."""
    try:
        while True:
            # Sleep until the next job, at most MAX_IDLE_WAIT_S at a time;
            # timetable_changed (schedule or plan added/changed) wakes it early
            mgr.timetable_changed.clear()
            now = time.time()
            mgr.start_due(now)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    mgr.timetable_changed.wait(), timeout=min(mgr.due_in(time.time()), MAX_IDLE_WAIT_S)
                )
    finally:
        await mgr.stop_timetable()


if __name__ == "__main__":
    asyncio.run(main())
