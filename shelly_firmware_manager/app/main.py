"""Entry point: load options, start both web servers, run the check schedule, the
timetable of the Schedules tab (schedules and scheduled installations) and the sensors
of the app in Home Assistant (states and its two events, see ha_sensors.py).

SIGTERM (stop by the Supervisor) and SIGINT shut the app down cleanly with exit
code 0; see main()."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp
import app_options
import ha_sensors
import manager_core
import schedule
from aiohttp import web
from aiohttp.log import server_logger
from download_server import CappedSite, ParserErrorLog, build_download_app
from manager import Manager
from shelly import plain
from tls import CertificatePins
from web_ui import build_ui_app

VERSION = "3.17.0-rc1"  # must match config.yaml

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
# Sensors in Home Assistant: after a wake-up the states are written this long later, so a
# burst of changes (e.g. installations that start together) becomes one write
SENSOR_SETTLE_S = 1.0
# Longest wait at the app stop for Home Assistant to take the busy sensor "off" (run_ha_sensors)
SENSOR_STOP_S = 3
# Wait before the Core WebSocket of the events is opened again: doubles after every failed
# attempt from RECONNECT_MIN_S up to RECONNECT_MAX_S; back to the start after a connection
# that lasted at least RECONNECT_MAX_S or after the option was turned off
RECONNECT_MIN_S = 5.0
RECONNECT_MAX_S = 60.0
# How often the event loop looks at the option ha_sensors (memory only, nothing is sent)
OPTION_POLL_S = 5.0
# WebSocket ping interval of the event connection: a connection lost without a close
# (e.g. Home Assistant restarted behind the proxy) is noticed within about this time
HA_WS_HEARTBEAT_S = 30.0
# Longest wait for each answer of the sign-in, and for the confirmation of all subscriptions
HA_WS_ANSWER_S = 30.0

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
    # DummyCookieJar: one session for all servers and devices, no cookie is kept or sent back
    async with aiohttp.ClientSession(
        headers={"User-Agent": USER_AGENT}, trust_env=False, cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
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
        loops = [
            asyncio.create_task(run_schedule(mgr)),
            asyncio.create_task(run_timetable(mgr)),
            asyncio.create_task(run_ha_sensors(mgr)),
            asyncio.create_task(run_ha_events(mgr)),
        ]
        stopper = asyncio.create_task(stop.wait())
        results: list[object] = []
        try:
            await asyncio.wait({*loops, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            log.info("Stopping – cancelling running work and saving the state")
            for task in (*loops, stopper, verifier):
                task.cancel()
            results = await asyncio.gather(*loops, stopper, verifier, return_exceptions=True)
            # Both servers in parallel: one SHUTDOWN_TIMEOUT_S (5 s), not one per server. With the
            # wait of the loops above for the busy sensor (at most SENSOR_STOP_S, 3 s) the stop takes
            # up to 8 s plus saving the state, inside the 10 s of the Supervisor
            await asyncio.gather(*(runner.cleanup() for runner in runners))
            log.info("Stopped")
        # A loop that ended with an error is reported (non-zero exit code)
        for result in results[: len(loops)]:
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


# ------------------------------------------------------------------ Sensors in Home Assistant


def sensors_on(mgr: Manager) -> bool:
    """True while the option ha_sensors is on (the states are shown, the events listened to)."""
    return mgr.options.get("ha_sensors") is True


def sensor_states(mgr: Manager) -> dict[str, dict[str, Any]]:
    """The states of the three entities now (ha_sensors.build_states), built from the rows of
    the devices (Installs.sensor_row: never an ID, an address or a message)."""
    rows = [mgr.sensor_row(key) for key in mgr.devices]
    installing = [mgr.devices.get(key, {}) for key in mgr.installing]
    return ha_sensors.build_states(
        rows,
        last_full_check=mgr.last_full_check,
        last_attempt=mgr.last_scan,
        failed=mgr.last_check_failed,
        activity=ha_sensors.activity_of(mgr.checking, bool(mgr.device_checks), installing),
        details=mgr.options.get("ha_sensor_details") is True,
    )


async def _states_request(mgr: Manager, method: str, entity_id: str, body: dict[str, Any] | None) -> int:
    """One request to the Core API (Supervisor proxy) for the state of entity_id; its HTTP
    status. Connection errors and timeouts are raised to the caller."""
    async with mgr.session.request(
        method,
        f"{manager_core.SUPERVISOR}/core/api/states/{entity_id}",
        headers=manager_core.supervisor_headers(mgr.token),
        json=body,
        timeout=manager_core.SUPERVISOR_TIMEOUT,
    ) as resp:
        return resp.status


async def write_states(mgr: Manager) -> str | None:
    """Write the states of the three entities (POST, every entity even if one fails).
    None if Home Assistant took all of them, else the first error (the caller logs it)."""
    error: str | None = None
    for entity_id, state in sensor_states(mgr).items():
        try:
            status = await _states_request(mgr, "POST", entity_id, state)
        except (TimeoutError, aiohttp.ClientError) as err:
            error = error or f"{entity_id}: {err or type(err).__name__}"
            continue
        if status >= 400:
            error = error or f"{entity_id}: HTTP {status}"
    return error


async def remove_states(mgr: Manager) -> None:
    """Remove the three entities from Home Assistant (DELETE, once each; an entity Home
    Assistant does not know any more counts as removed). Errors are only logged: a state
    left behind is gone after the next start of Home Assistant."""
    removed = True
    for entity_id in ha_sensors.ENTITIES:
        try:
            status = await _states_request(mgr, "DELETE", entity_id, None)
        except (TimeoutError, aiohttp.ClientError) as err:
            log.warning("Sensor %s not removed from Home Assistant: %s", entity_id, err or type(err).__name__)
            removed = False
            continue
        if status >= 400 and status != 404:
            removed = False
            log.warning("Sensor %s not removed from Home Assistant: HTTP %s", entity_id, status)
    if removed:
        log.info("Sensors removed from Home Assistant")


async def run_ha_sensors(mgr: Manager) -> None:
    """Keep the sensors of the app in Home Assistant up to date until cancelled.

    While the option ha_sensors is on, all three states are written after every wake-up by
    sensors_changed (check finished, check or installation started or ended, options changed,
    Home Assistant started or the event connection opened anew) and at least every
    ha_sensors.REFRESH_S. Turning the option off removes the entities once (a stop from the
    start of the removal on writes nothing any more). A failed write
    is logged once until a write succeeds again (app log only). An unexpected error of one
    round (any Exception but the cancellation at the app stop) does not stop the app: it is
    logged once with its traceback until a round succeeds again, and the next round follows
    after RECONNECT_MIN_S, doubled after every failed round up to RECONNECT_MAX_S.
    Cancelled at the app stop while the states are shown, the busy sensor is written "off"
    first (stop_busy, at most SENSOR_STOP_S), so Home Assistant does not keep showing work of
    a stopped app; then the cancellation goes on."""
    shown = False  # states written by this run: removed when the option is turned off
    removing = False  # the option was turned off, the removal has not ended yet
    failing = False  # the last write failed (logged once)
    delay = RECONNECT_MIN_S  # pause after an unexpected error of a round
    broken = False  # an unexpected error was logged and no round has succeeded since
    try:
        while True:
            mgr.sensors_changed.clear()
            timeout: float | None = None
            try:
                if sensors_on(mgr):
                    error = await write_states(mgr)
                    if error and not failing:
                        log.warning("Sensors not written to Home Assistant (%s) – tried again later", error)
                    elif not error and failing:
                        log.info("Sensors written to Home Assistant again")
                    failing, shown, timeout = error is not None, True, ha_sensors.REFRESH_S
                    removing = False
                elif shown or removing:
                    # Set before the first DELETE: a stop meanwhile must not write the busy sensor again
                    shown, removing = False, True
                    await remove_states(mgr)
                    failing, removing = False, False
            except Exception:
                if not broken:
                    log.exception("Unexpected error while updating the sensors in Home Assistant – tried again later")
                broken = True
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_S)
                continue
            if broken:
                log.info("Sensors in Home Assistant updated again")
            delay, broken = RECONNECT_MIN_S, False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(mgr.sensors_changed.wait(), timeout=timeout)
                await asyncio.sleep(SENSOR_SETTLE_S)  # woken by a change: let a burst settle
    except asyncio.CancelledError:
        if shown:
            await stop_busy(mgr)
        raise


async def stop_busy(mgr: Manager) -> None:
    """Write the busy sensor "off" (no activity) at the app stop, waiting at most SENSOR_STOP_S
    for Home Assistant; a failure, no answer or an unexpected error is only logged (the stop
    goes on)."""
    try:
        state = sensor_states(mgr)[ha_sensors.SENSOR_BUSY]
        off = {"state": "off", "attributes": {**state["attributes"], "activity": None}}
        status = await asyncio.wait_for(_states_request(mgr, "POST", ha_sensors.SENSOR_BUSY, off), SENSOR_STOP_S)
    except (TimeoutError, aiohttp.ClientError) as err:
        log.warning("Busy sensor not turned off in Home Assistant: %s", err or type(err).__name__)
        return
    except Exception:  # the stop of the app goes on whatever happened here
        log.exception("Unexpected error while turning the busy sensor off in Home Assistant")
        return
    if status >= 400:
        log.warning("Busy sensor not turned off in Home Assistant: HTTP %s", status)


async def _ha_answer(ws: aiohttp.ClientWebSocketResponse) -> list[dict[str, Any]]:
    """The JSON objects of the next text message of Home Assistant (one object, or a list of
    them); anything but a text message ends the connection (ConnectionError)."""
    msg = await ws.receive()
    if msg.type is not aiohttp.WSMsgType.TEXT:
        raise ConnectionError(f"connection ended ({msg.type.name})")
    data = json.loads(msg.data)
    items = data if isinstance(data, list) else [data]
    return [item for item in items if isinstance(item, dict)]


async def _ha_expect(ws: aiohttp.ClientWebSocketResponse, kind: str) -> None:
    """Wait (at most HA_WS_ANSWER_S) for a message of type kind during the sign-in."""
    async with asyncio.timeout(HA_WS_ANSWER_S):
        while True:
            for item in await _ha_answer(ws):
                if item.get("type") == kind:
                    return
                if item.get("type") == "auth_invalid":
                    raise ConnectionError("authentication with Home Assistant failed")


async def listen_ha_events(mgr: Manager, connected: Callable[[], None]) -> None:
    """One Core WebSocket connection (Supervisor proxy) that listens for ha_sensors.CHECK_EVENT,
    INSTALL_EVENT and STARTED_EVENT; returns when the option ha_sensors is turned off.

    Sign-in as HaConnection._open (greeting auth_required, the token, auth_ok), then one
    subscribe_events per event. An event is recognised by its subscription only: the event
    data is never read. CHECK_EVENT starts a check (Checks.check_from_ha), INSTALL_EVENT the
    installation of the updates that are ready (Installs.install_from_ha, only with its own
    option), STARTED_EVENT and every new connection write the states anew (Home Assistant may
    have restarted). connected is called once all subscriptions are confirmed. A lost connection, a refused
    subscription, one not confirmed within HA_WS_ANSWER_S or an unreadable message raises."""
    ws_url = manager_core.SUPERVISOR.replace("http", "ws", 1) + "/core/websocket"
    async with mgr.session.ws_connect(
        ws_url, heartbeat=HA_WS_HEARTBEAT_S, timeout=aiohttp.ClientWSTimeout(ws_close=10)
    ) as ws:
        await _ha_expect(ws, "auth_required")
        await ws.send_json({"type": "auth", "access_token": mgr.token})
        await _ha_expect(ws, "auth_ok")
        subscriptions = {1: ha_sensors.CHECK_EVENT, 2: ha_sensors.STARTED_EVENT, 3: ha_sensors.INSTALL_EVENT}
        for sub_id, event_type in subscriptions.items():
            await ws.send_json({"id": sub_id, "type": "subscribe_events", "event_type": event_type})
        confirmed: set[int] = set()
        confirm_by = time.monotonic() + HA_WS_ANSWER_S
        receiving: asyncio.Future[list[dict[str, Any]]] = asyncio.ensure_future(_ha_answer(ws))
        try:
            while sensors_on(mgr):
                pending = len(confirmed) < len(subscriptions)
                left = confirm_by - time.monotonic()
                if pending and left <= 0:
                    raise ConnectionError("subscriptions not confirmed by Home Assistant in time")
                wait_s = min(OPTION_POLL_S, left) if pending else OPTION_POLL_S
                done, _ = await asyncio.wait({receiving}, timeout=wait_s)
                if not done:
                    continue
                items = receiving.result()
                receiving = asyncio.ensure_future(_ha_answer(ws))
                for item in items:
                    answer_id, kind = item.get("id"), item.get("type")
                    if not isinstance(answer_id, int) or answer_id not in subscriptions:
                        continue
                    if kind == "result":
                        if item.get("success") is not True:
                            raise ConnectionError("subscription refused by Home Assistant")
                        confirmed.add(answer_id)
                        if len(confirmed) == len(subscriptions):
                            connected()
                            mgr.sensors_changed.set()  # Home Assistant may have restarted
                    elif kind == "event" and subscriptions[answer_id] == ha_sensors.CHECK_EVENT:
                        mgr.check_from_ha()
                    elif kind == "event" and subscriptions[answer_id] == ha_sensors.INSTALL_EVENT:
                        mgr.install_from_ha()
                    elif kind == "event":
                        mgr.sensors_changed.set()  # Home Assistant started: its states are gone
        finally:
            receiving.cancel()
            await asyncio.gather(receiving, return_exceptions=True)


async def run_ha_events(mgr: Manager) -> None:
    """Listen for the events of Home Assistant while the option ha_sensors is on, until
    cancelled (listen_ha_events). A lost or failed connection is opened again after
    RECONNECT_MIN_S, doubled after every failure up to RECONNECT_MAX_S; a lost connection is
    logged once until one is open again. An unexpected error of a connection (any Exception
    but the cancellation at the app stop, e.g. of the check it starts) does not stop the app:
    it is logged once with its traceback until a connection is open again, then the same
    back-off applies. A check and installations started by an event are cancelled with it."""
    delay = RECONNECT_MIN_S
    lost = False  # a failure was logged and no connection has been open since
    quiet = False  # a connection was confirmed and logged while the option is on

    def connected() -> None:
        """All subscriptions confirmed: logged at the first connection after the option was
        turned on and after a logged loss."""
        nonlocal lost, quiet
        if lost or not quiet:
            log.info("Listening for the events of Home Assistant")
        lost, quiet = False, True

    try:
        while True:
            if not sensors_on(mgr):
                delay, lost, quiet = RECONNECT_MIN_S, False, False
                await asyncio.sleep(OPTION_POLL_S)
                continue
            opened = time.monotonic()
            try:
                await listen_ha_events(mgr, connected)
                delay = RECONNECT_MIN_S
                continue  # the option was turned off
            except (TimeoutError, OSError, ValueError, aiohttp.ClientError) as err:
                if not lost:
                    log.warning("Event connection to Home Assistant lost: %s", err or type(err).__name__)
                lost = True
            except Exception:
                if not lost:
                    log.exception("Unexpected error of the event connection to Home Assistant – opened again later")
                lost = True
            if time.monotonic() - opened >= RECONNECT_MAX_S:
                delay = RECONNECT_MIN_S  # it was open for a while: start the back-off anew
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_S)
    finally:
        running = [task for task in (mgr.ha_check, mgr.ha_install) if task is not None and not task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
