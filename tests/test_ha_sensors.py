"""Sensors of the app in Home Assistant: the states built by ha_sensors (pure functions),
the rows main.sensor_states prepares from the manager, the check and the installations
started by the events of Home Assistant (Checks.check_from_ha, Installs.install_from_ha) and the wake-ups of the sensor loop (sensors_changed).

The requests to Home Assistant themselves are tested in test_ha_api.py."""

import asyncio
import json
import time

import data_paths
import ha_sensors
import main
import manager
import manager_checks
import manager_core
import manager_installs
import pytest
import shelly_net
from conftest import OPTIONS, A, B, C


def row(name, section="updates", held=False, installed="1.0.0", available="1.1.0"):
    """A device row as main.sensor_states prepares it."""
    return {"name": name, "section": section, "held": held, "installed": installed, "available": available}


def states(rows, **kwargs):
    """build_states with neutral defaults for the arguments a test does not name."""
    args = {"last_full_check": None, "last_attempt": None, "failed": False, "activity": None, "details": False}
    return ha_sensors.build_states(rows, **{**args, **kwargs})


def test_update_sensor_counts_stable_updates_that_are_not_held():
    """The state counts the devices of the updates section that are not held back; beta
    updates (not held) and devices that need attention are attributes; without details no
    device list."""
    rows = [row("A"), row("B", held=True), row("C", section="beta"), row("D", section="beta", held=True),
            row("E", section="attention"), row("F", section="up_to_date")]
    updates = states(rows)[ha_sensors.SENSOR_UPDATES]
    assert updates["state"] == "1"
    assert updates["attributes"] == {"beta_updates": 1, "errors": 1, "icon": "mdi:update",
                                     "friendly_name": "Shelly Firmware Manager updates"}


def test_device_list_is_sorted_and_cut_below_the_limit():
    """With details the counted devices are listed by name (name, installed, available only),
    cut from the end until the JSON fits into DETAILS_MAX bytes; texts are clipped and lose
    control characters."""
    listed = states([row("b"), row("A"), row("c\nd", held=True)], details=True)[ha_sensors.SENSOR_UPDATES]
    assert listed["attributes"]["devices"] == [{"name": "A", "installed": "1.0.0", "available": "1.1.0"},
                                               {"name": "b", "installed": "1.0.0", "available": "1.1.0"}]
    many = [row(f"Device {i:04d} " + "x" * 80) for i in range(400)]
    devices = states(many, details=True)[ha_sensors.SENSOR_UPDATES]["attributes"]["devices"]
    size = len(json.dumps(devices, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= ha_sensors.DETAILS_MAX < size + 120  # cut, but not more than needed
    assert devices[0]["name"].startswith("Device 0000") and len(devices[0]["name"]) == ha_sensors.TEXT_MAX
    assert states([row("Ü\u202e")], details=True)[ha_sensors.SENSOR_UPDATES]["attributes"]["devices"][0]["name"] == "Ü"
    assert states(many)[ha_sensors.SENSOR_UPDATES]["state"] == "400"  # the count is never cut


def test_last_check_and_busy_sensors():
    """last_check: ISO time in UTC or "unknown", the last attempt and whether it failed;
    busy: on/off with its activity."""
    built = states([], last_full_check=0, last_attempt=60, failed=True, activity="install")
    assert built[ha_sensors.SENSOR_LAST_CHECK] == {
        "state": "1970-01-01T00:00:00+00:00",
        "attributes": {"device_class": "timestamp", "last_attempt": "1970-01-01T00:01:00+00:00", "failed": True,
                       "friendly_name": "Shelly Firmware Manager last check", "icon": "mdi:update"},
    }
    assert built[ha_sensors.SENSOR_BUSY] == {
        "state": "on",
        "attributes": {"activity": "install", "device_class": "running", "friendly_name": "Shelly Firmware Manager busy"},
    }
    idle = states([])
    assert idle[ha_sensors.SENSOR_LAST_CHECK]["state"] == "unknown"
    assert idle[ha_sensors.SENSOR_LAST_CHECK]["attributes"]["last_attempt"] is None
    assert idle[ha_sensors.SENSOR_BUSY]["state"] == "off" and idle[ha_sensors.SENSOR_BUSY]["attributes"]["activity"] is None
    assert set(idle) == set(ha_sensors.ENTITIES)


def test_activity():
    """A check wins over installations, a downgrade over an update."""
    assert ha_sensors.activity_of(True, False, [{"downgrade": True}]) == "check"
    assert ha_sensors.activity_of(False, True, []) == "check"
    assert ha_sensors.activity_of(False, False, [{}, {"downgrade": True}]) == "downgrade"
    assert ha_sensors.activity_of(False, False, [{}]) == "install"
    assert ha_sensors.activity_of(False, False, []) is None


async def test_sensors_never_hold_ids_addresses_or_messages(mgr, net):
    """The states built from the manager hold names, versions and counts only: no device ID,
    IP or MAC address and no message text, also with the device list."""
    mgr.options = {**mgr.options, "ha_sensors": True, "ha_sensor_details": True}
    await mgr.scan()
    mgr.devices[B].update(status=manager_core.STATUS_ERROR, message="Secret failure text")
    built = main.sensor_states(mgr)
    text = json.dumps(built)
    for device_id, dev in mgr.devices.items():
        assert device_id not in text
        assert shelly_net.origin_ip(str(dev["origin"])) not in text
        mac = str(dev.get("mac") or "")
        assert mac and mac.lower() not in text.lower() and mac.replace(":", "").lower() not in text.lower()
    assert "Secret failure text" not in text
    counted = [i for i in mgr.devices if mgr.shown_section(i) == "updates" and mgr.held_version(i) is None]
    assert counted  # the device list is not empty
    assert built[ha_sensors.SENSOR_UPDATES]["state"] == str(len(counted))
    names = [d["name"] for d in built[ha_sensors.SENSOR_UPDATES]["attributes"]["devices"]]
    assert names == sorted((mgr.devices[i]["name"] for i in counted), key=str.casefold)
    assert built[ha_sensors.SENSOR_UPDATES]["attributes"]["errors"] >= 1
    mgr.options = {**mgr.options, "ha_sensor_details": False}
    assert "devices" not in main.sensor_states(mgr)[ha_sensors.SENSOR_UPDATES]["attributes"]


async def test_busy_sensor_follows_checks_and_installations(mgr, net):
    """busy is on while a check is reserved or runs and while devices are installed
    (downgrade named); the sensor loop is woken at each change."""
    await mgr.scan()
    mgr.sensors_changed.clear()
    mgr.reserve_check("device", A)
    assert mgr.sensors_changed.is_set()
    assert main.sensor_states(mgr)[ha_sensors.SENSOR_BUSY]["attributes"]["activity"] == "check"
    mgr.sensors_changed.clear()
    await mgr.check_device(A, "u")
    assert mgr.sensors_changed.is_set()
    assert main.sensor_states(mgr)[ha_sensors.SENSOR_BUSY]["state"] == "off"
    mgr.installing.add(C)
    mgr.devices[C]["downgrade"] = True
    assert main.sensor_states(mgr)[ha_sensors.SENSOR_BUSY]["attributes"]["activity"] == "downgrade"
    mgr.devices[C].pop("downgrade")
    assert main.sensor_states(mgr)[ha_sensors.SENSOR_BUSY]["attributes"]["activity"] == "install"


async def test_last_full_check_is_stored(mgr, net):
    """A full check that ran through sets last_full_check and clears last_check_failed; a failed
    one only sets last_check_failed (last attempt = last_scan); both are kept in state.json."""
    mgr.sensors_changed.clear()
    await mgr.scan()
    assert mgr.sensors_changed.is_set()
    done = mgr.last_full_check
    assert done is not None and done == mgr.last_scan and mgr.last_check_failed is False

    async def broken():
        raise RuntimeError("registry down")

    mgr._registry = broken
    await asyncio.sleep(1.1)  # a later second for last_scan
    await mgr.scan()
    assert mgr.last_full_check == done and mgr.last_check_failed is True and mgr.last_scan > done
    stored = json.loads(data_paths.STATE_FILE.read_text())
    assert stored["last_full_check"] == done and stored["last_check_failed"] is True
    again = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert again.last_full_check == done and again.last_check_failed is True
    built = main.sensor_states(again)[ha_sensors.SENSOR_LAST_CHECK]
    assert built["attributes"]["failed"] is True and built["state"].endswith("+00:00")


async def test_missing_check_times_of_an_older_state(mgr, net):
    """A state file without the two fields (older version) reads as never checked, not failed."""
    await mgr.scan()
    stored = json.loads(data_paths.STATE_FILE.read_text())
    stored.pop("last_full_check")
    stored["last_check_failed"] = "yes"  # anything but true counts as false
    data_paths.STATE_FILE.write_text(json.dumps(stored))
    again = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert again.last_full_check is None and again.last_check_failed is False


def ha_events(m):
    """Activity log entries of checks started or ignored by the event of Home Assistant."""
    return [e for e in m.events.entries if e["kind"] == "check" and e.get("trigger") == "ha_event"]


async def test_check_event_starts_one_check_per_cooldown(mgr, net, monkeypatch, caplog):
    """The check event starts a full check in the background (user "Home Assistant", trigger
    "ha_event"), never an installation. Within the cooldown further events are ignored: one
    activity log entry per cooldown window, then the app log only. Option off: nothing."""
    assert mgr.check_from_ha() is False and not ha_events(mgr) and mgr.ha_check is None  # option off
    mgr.options = {**mgr.options, "ha_sensors": True}
    installs = []
    monkeypatch.setattr(mgr, "install", lambda *args, **kwargs: installs.append(args))
    assert mgr.check_from_ha() is True
    assert mgr.checking  # reserved at once: a second request cannot start another check
    assert await mgr.ha_check is True
    entry = ha_events(mgr)[-1]
    assert entry["user"] == ha_sensors.HA_USER and entry["devices"] == len(mgr.devices) and not installs
    assert mgr.last_full_check is not None
    for _ in range(3):
        assert mgr.check_from_ha() is False
    ignored = ha_events(mgr)[1:]
    assert len(ignored) == 1 and ignored[0]["severity"] == "warning" and ignored[0]["devices"] == 0
    assert ignored[0]["result"] == f"Ignored: {manager_checks.HA_COOLDOWN}" and ignored[0]["user"] == ha_sensors.HA_USER
    assert sum("Check event of Home Assistant ignored" in r.getMessage() for r in caplog.records) == 3
    now = time.monotonic()
    mgr.ha_check_at = now - ha_sensors.COOLDOWN_S  # the cooldown is over
    mgr.ha_discard_logged_at = now - ha_sensors.COOLDOWN_S
    mgr.installing.add(A)  # but an installation runs
    assert mgr.check_from_ha() is False
    blocked = ha_events(mgr)[-1]
    assert blocked["result"] == f"Ignored: {mgr.block_text(manager_core.BLOCK_INSTALLING)}" == f"Ignored: {blocked['skipped']}"
    mgr.installing.discard(A)
    mgr.ha_discard_logged_at = None
    mgr.first_start_open = True  # the first-start question blocks it as well
    assert mgr.check_from_ha() is False
    assert ha_events(mgr)[-1]["result"] == f"Ignored: {manager_core.FIRST_START_BLOCK}"


async def test_sensor_options_wake_the_loop_without_a_restart(mgr, monkeypatch):
    """Both options apply without a restart; saving one wakes the sensor loop."""
    monkeypatch.setattr(manager_core.app_options, "write_settings", lambda _options: None)
    mgr.sensors_changed.clear()
    assert await mgr.save_options({"ha_sensors": True}, "alice") == ["ha_sensors"]
    assert mgr.sensors_changed.is_set() and mgr.options["ha_sensors"] is True
    mgr.sensors_changed.clear()
    await mgr.save_options({"base_color": "teal"}, "alice")
    assert not mgr.sensors_changed.is_set()
    await mgr.save_options({"ha_sensor_details": True}, "alice")
    assert mgr.sensors_changed.is_set()


@pytest.mark.parametrize("details", [True, False])
def test_details_are_stored_as_given(details):
    """ha_sensor_details is stored as given while ha_sensors is off (no validation error)."""
    new, changed = manager_core.app_options.merge(
        manager_core.app_options.with_defaults(dict(OPTIONS)), {"ha_sensors": False, "ha_sensor_details": details}
    )
    assert new["ha_sensor_details"] is details and changed == (["ha_sensor_details"] if details else [])


# ---------------------------------------------------------------- Install event


def install_events(m):
    """Activity log entries of ignored install events of Home Assistant."""
    return [e for e in m.events.entries if e["kind"] == "install" and e.get("trigger") == "ha_event"]


@pytest.fixture
async def ready(mgr, net):
    """A checked manager with both options on (A and C have an update that is ready), the
    installations replaced: calls = (device ID, SHA-256, user), results per device ID
    (default: installed) and the notifications sent."""
    await mgr.scan()
    mgr.options = {**mgr.options, "ha_sensors": True, "ha_install_event": True}
    mgr.calls, mgr.results, mgr.notes = [], {}, []

    async def install(device_id, sha, approved_by, **_kwargs):
        assert device_id in mgr.notify_muted  # one notification for all of them
        mgr.calls.append((device_id, sha, approved_by))
        result = mgr.results.get(device_id, True)
        if isinstance(result, Exception):
            raise result
        return result

    async def notify(*args):
        mgr.notes.append(args)
        return True

    mgr.install, mgr.notify = install, notify
    return mgr


async def test_install_event_installs_the_counted_updates(ready):
    """The event installs exactly the devices the update sensor counts whose file is ready,
    each with the SHA-256 of its file, as "Home Assistant"; one notification with the sum."""
    m = ready
    counted = main.sensor_states(m)[ha_sensors.SENSOR_UPDATES]["state"]
    assert m.install_from_ha() is True
    await m.ha_install
    assert sorted(m.calls) == [(i, m.devices[i]["sha256"], ha_sensors.HA_USER) for i in (A, C)]
    assert counted == str(len(m.calls)) and not m.notify_muted and not install_events(m)
    assert m.notes == [(manager_installs.NOTIFY_TITLE_HA, "2 of 2 installed.", "sfm_ha_install")]


async def test_install_event_notification_names_the_failures(ready, caplog):
    """A failed, an unexpectedly ended and a not started installation do not stop the others."""
    m = ready
    m.results = {A: False, C: RuntimeError("bug")}
    m.devices[A].update(status=manager_core.STATUS_ERROR, message="No answer")
    m.ha_install_at = None
    await m._install_for_ha([(A, "s"), (C, "s")])
    text = m.notes[0][1].splitlines()
    assert text[0] == "0 of 2 installed." and "Kitchen" in text[1] and "No answer" in text[1]
    assert "Garage" in text[2] and text[2].endswith("not started") and "unexpected error" in caplog.text


@pytest.mark.parametrize("change", [
    {"beta": True},
    {"status": manager_core.STATUS_ERROR, "install_failed": True},  # a retry needs the user
    {"status": manager_core.STATUS_ERROR, "store_fallback": True},  # so does a risk
    {"status": manager_core.STATUS_AVAILABLE, "file": None},  # nothing provided yet
    {"status": manager_core.STATUS_ASLEEP},
    {"battery": True},  # awake at its last check, but it sleeps again soon
    {"status": manager_core.STATUS_UNCLEAR, "updated": True},
    {"planned": {"at": 1}},
    {"ignored": True},
    {"removed": True},
    {"address_issue": "home_assistant", "status": manager_core.STATUS_ERROR, "file": None},
])
async def test_install_event_leaves_unfit_devices_out(ready, change):
    """Never a beta version, a retry, a risky stored version, a scheduled installation, a
    battery device or a device without a provided file."""
    ready.devices[A].update(change)
    assert [device_id for device_id, _sha in ready._ha_targets()] == [C]


async def test_install_event_respects_the_hold_and_the_gen1_option(ready, monkeypatch):
    """A version held back by offer_after_days is not counted, so not installed; Gen1 only
    while Gen1 updates are enabled."""
    monkeypatch.setattr(ready, "held_version", lambda device_id: "1.5.0" if device_id == A else None)
    assert [i for i, _sha in ready._ha_targets()] == [C]
    ready.devices[C]["gen"] = 1
    ready.gen1_enabled = False
    assert ready._ha_targets() == []


async def test_install_event_needs_both_options(ready):
    """Off (default) or without the sensors: the event does nothing and writes nothing."""
    for options in ({"ha_install_event": False}, {"ha_sensors": False}, {"ha_install_event": "yes"}):
        kept, ready.options = ready.options, {**ready.options, **options}
        assert ready.install_from_ha() is False and not install_events(ready) and ready.ha_install is None
        ready.options = kept


async def test_install_event_cooldown_and_running_work(ready, caplog):
    """Within the cooldown and while work runs the event is ignored: one activity log entry per
    window, the app log always. Its cooldown is its own: the check event is not blocked by it."""
    m = ready
    assert m.install_from_ha() is True
    await m.ha_install
    for _ in range(3):
        assert m.install_from_ha() is False
    entries = install_events(m)
    assert len(entries) == 1 and entries[0]["severity"] == "warning" and entries[0]["event"] == "ignored"
    assert entries[0]["skipped"] == manager_installs.HA_INSTALL_COOLDOWN and entries[0]["user"] == ha_sensors.HA_USER
    assert entries[0]["result"] == f"Ignored: {manager_installs.HA_INSTALL_COOLDOWN}"
    assert sum("Install event of Home Assistant ignored" in r.getMessage() for r in caplog.records) == 3
    assert len(m.calls) == 2 and m.ha_check_at is None
    m.ha_install_at = m.ha_install_discard_at = time.monotonic() - ha_sensors.COOLDOWN_S
    m.reserve_check()
    assert m.install_from_ha() is False
    assert install_events(m)[-1]["skipped"] == m.block_text(manager_core.BLOCK_SCANNING)
    m._end_check()


async def test_install_event_without_a_fitting_device(ready):
    """Nothing to install: one log entry and no cooldown; without a usable download base URL
    the entry names that reason."""
    m = ready
    for device_id in (A, C):
        m.devices[device_id].update(status=manager_core.STATUS_CURRENT, file=None)
    assert m.install_from_ha() is False and m.install_from_ha() is False
    assert [e["skipped"] for e in install_events(m)] == [manager_installs.HA_NO_DEVICE]
    assert m.ha_install_at is None and m.ha_install is None and not m.notes
    m.ha_install_discard_at = None
    m.download_base = ""
    assert m.install_from_ha() is False
    assert install_events(m)[-1]["skipped"] == manager_core.DOWNLOAD_BASE_MESSAGES["missing"]
