"""Full and single-device checks: progress, reservation, single flight, cancellation,
ignored devices, Reload Device Info, log severity, changelogs, unexpected errors, removed
and other Shellys, host names, Home Assistant hints and the listing of not listed Shellys.
Offer logic and the manufacturer's server: test_offers.py.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import asyncio
import ipaddress
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import changelog
import data_paths
import device_tls
import manager_checks
import manager_core
import pytest
import shelly
import shelly_cloud
import shelly_net
from conftest import A, B, C
from helpers import make_manager, store
from shelly import ShellyError


async def test_full_check_provides_firmware_and_reuses_download(mgr, net):
    """One download per firmware, reused for the second device; progress is cleared."""
    assert await mgr.scan(user="u")
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY
    assert mgr.devices[B]["status"] == manager_core.STATUS_CURRENT
    assert net.downloads == 1  # second device reuses the stored file
    assert net.offer_calls == 2  # one request per firmware ID and installed version (1.4.0, 1.5.0)
    assert mgr.progress is None and mgr.activity == {} and not mgr.checking
    assert mgr.last_scan and mgr.schedule_changed.is_set()
    for dev in mgr.devices.values():
        assert dev["last_success"] == dev["last_check"]


async def test_single_check_keeps_last_scan_and_logs(mgr, net):
    """Single-device check: only this device, last_scan and schedule unchanged."""
    await mgr.scan()
    mgr.last_scan -= 5  # back-dated instead of waiting for the clock to tick
    before = mgr.last_scan
    other = dict(mgr.devices[B])
    mgr.schedule_changed.clear()
    net.devices[A] = ("Kitchen", "192.168.1.10", "1.5.0", "1.5.0")  # updated meanwhile
    result = await mgr.check_device(A, user="alice")
    assert result == {"status": manager_core.STATUS_CURRENT, "error": None}
    assert mgr.last_scan == before
    assert not mgr.schedule_changed.is_set()
    assert mgr.devices[B] == other  # other devices untouched
    assert mgr.devices[A]["last_check"] > before
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert entry["trigger"] == "device" and entry["devices"] == 1 and entry["user"] == "alice"


async def test_downloads_and_checks_name_the_user(mgr, net):
    """A download is logged with the user of the check that fetched it; scheduled
    checks and their downloads name "Schedule"."""
    assert await mgr.scan(user="alice")
    [download] = [e for e in mgr.events.entries if e["kind"] == "download"]
    [check] = [e for e in mgr.events.entries if e["kind"] == "check"]
    assert download["user"] == check["user"] == "alice"
    assert mgr._scan_user is None and mgr._check_users == {}
    mgr.devices.clear()
    for name in list(mgr.firmware):
        (data_paths.FW_DIR / name).unlink()
    mgr.firmware.clear()
    assert await mgr.scan(automatic=True)
    download, check = ([e for e in mgr.events.entries if e["kind"] == kind][-1] for kind in ("download", "check"))
    assert download["user"] == check["user"] == manager_checks.SCHEDULE_USER == "Schedule"


async def test_single_check_downloads_missing_firmware(mgr, net):
    """Missing firmware is downloaded like in the full check; stored firmware is reused."""
    mgr.devices[A] = {"name": "Kitchen"}
    await mgr.check_device(A)
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY and net.downloads == 1
    mgr.devices[C] = {"name": "Garage"}
    await mgr.check_device(C)
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY and net.downloads == 1


async def test_single_check_error_keeps_last_success(mgr, net):
    """A failed attempt updates last_check, keeps last_success and the known firmware."""
    await mgr.scan()
    mgr.devices[B]["last_success"] -= 5  # back-dated instead of waiting for the clock to tick
    mgr.devices[B]["last_check"] -= 5
    success = mgr.devices[B]["last_success"]
    net.unreachable.add(B)
    result = await mgr.check_device(B)
    dev = mgr.devices[B]
    assert result["status"] == manager_core.STATUS_ERROR
    assert dev["last_success"] == success < dev["last_check"]
    assert dev["version"] == "1.5.0"


async def test_battery_device_not_reachable_is_asleep(mgr, net):
    """A battery device detected while awake stays marked; when it does not answer, a
    check shows it as asleep (warning in the log, not an error) and keeps the known
    firmware. A device without the marker, or a battery device that answers with an
    error, is an error as before."""
    net.battery.add(B)
    await mgr.scan()
    assert mgr.devices[B]["battery"] is True and mgr.devices[A]["battery"] is False
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == B)["battery"] is True
    net.asleep.update({A, B})
    await mgr.scan()
    dev = mgr.devices[B]
    assert dev["status"] == manager_core.STATUS_ASLEEP and dev["battery"] is True
    assert dev["message"].startswith("Battery device asleep") and dev["version"] == "1.5.0"
    assert mgr.devices[A]["status"] == manager_core.STATUS_ERROR
    log = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    asleep = next(f for f in log["findings"] if f["device"] == "Hall")
    assert asleep["severity"] == "warning" and asleep["error"].startswith("Battery device asleep")
    net.asleep.clear()
    net.unreachable.add(B)  # an answer of the device, not a missing one
    await mgr.check_device(B)
    assert mgr.devices[B]["status"] == manager_core.STATUS_ERROR


@pytest.mark.parametrize("failure", ["unreachable", "asleep", "address"])
async def test_failed_check_drops_the_store_fallback(mgr, net, monkeypatch, failure):
    """A stored version offered without the server's answer ends with the next check: a
    check that fails before the server is asked (an error answer, a battery device asleep,
    no usable address) leaves the device without an offer, showing its error – no Install,
    no approval; the stored file stays."""
    name, sha = store(mgr, "Plus1", "1.6.0")
    net.offer_error = shelly.ShellyError("408, 'Request Timeout'")
    if failure == "asleep":
        net.battery.add(B)
    await mgr.scan()  # B: 1.5.0, stored 1.6.0 offered for a manual installation
    dev = mgr.devices[B]
    assert dev["store_fallback"] is True and mgr.approval_matches(B, sha)
    if failure == "unreachable":
        net.unreachable.add(B)
    elif failure == "asleep":
        net.asleep.add(B)
    else:

        async def no_address(_url):
            raise shelly_net.AddressError(shelly_net.ADDRESS_UNRESOLVED, "Host name hall.local could not be resolved")

        monkeypatch.setattr(shelly_net, "resolve_device_origin", no_address)
    await mgr.check_device(B)
    expected = manager_core.STATUS_ASLEEP if failure == "asleep" else manager_core.STATUS_ERROR
    assert dev["status"] == expected and "store_fallback" not in dev
    assert (dev["file"], dev["sha256"], dev["offer_version"], dev["offer_source"]) == (None, None, None, None)
    assert not manager_core.holds_file(dev) and not mgr.approval_matches(B, sha)
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == B)
    assert view["install_blocker"] == manager_core.BLOCK_NOT_PROVIDED and view["retry"] is False
    asleep = failure == "asleep"
    assert view["section"] == (manager_core.SECTION_ASLEEP if asleep else manager_core.SECTION_ATTENTION)
    assert name in mgr.firmware  # the stored file itself stays


async def test_single_check_of_a_removed_device(mgr, net):
    """Device removed from the registry: marked removed and checked at its last
    address while it answers there (warning finding); not reachable: error finding,
    the last result stays."""
    await mgr.scan()
    net.removed.add(C)
    net.devices[C] = ("Garage", "192.168.1.12", "1.5.0", "1.5.0")  # updated meanwhile
    result = await mgr.check_device(C)
    dev = mgr.devices[C]
    assert dev["removed"] and dev["removed_reachable"] is True and result["error"] is None
    assert dev["status"] == manager_core.STATUS_CURRENT and dev["version"] == "1.5.0"
    entry = mgr.events.entries[-1]
    assert entry["severity"] == "warning" and entry["findings"][0]["removed"] is True
    assert "still reachable" in entry["findings"][0]["error"] and "1 removed" in entry["result"]
    net.unreachable.add(C)
    await mgr.check_device(C)
    assert dev["removed_reachable"] is False and dev["status"] == manager_core.STATUS_CURRENT
    entry = mgr.events.entries[-1]
    assert entry["severity"] == "error" and len(entry["findings"]) == 1
    assert "no longer reachable" in entry["findings"][0]["error"]


def _dropped(mgr):
    """The log entries of devices a check dropped from the list."""
    return [e for e in mgr.events.entries if e["kind"] == "device" and e.get("action") == "forgotten"]


async def test_full_check_drops_never_reached_devices_that_left_home_assistant(mgr, net, caplog):
    """A device that never answered the app and is no longer in Home Assistant leaves the
    list at the next full check, also one marked removed before; its stored password goes
    with it, the app log and the activity log name it with the user of the check and the
    reason. The check itself does not count it as removed."""
    net.unreachable |= {A, C}
    await mgr.scan()
    assert "mac" not in mgr.devices[A] and "last_success" not in mgr.devices[A]
    mgr.devices[C]["removed"] = 5  # marked by an earlier check
    mgr.credentials.entries[A] = {"gen": 2, "realm": "shelly-a", "ha1": "0" * 64}
    net.removed |= {A, C}
    with caplog.at_level(logging.INFO, "sfm.manager"):
        await mgr.scan(user="alice")
    assert set(mgr.devices) == {B} and A not in mgr.credentials.entries
    assert [(e["device"], e["user"], e["reason"]) for e in _dropped(mgr)] == [
        ("Kitchen", "alice", "never reached, no longer in Home Assistant"),
        ("Garage", "alice", "never reached, no longer in Home Assistant"),
    ]
    assert "Removed device Kitchen removed from the list by alice (never reached, no longer in Home Assistant)" in caplog.text
    check = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert "removed" not in check["result"] and check["severity"] == "success"
    assert mgr.activity == {} and mgr.progress is None
    assert set(json.loads(data_paths.STATE_FILE.read_text())["devices"]) == {B}


async def test_scheduled_check_names_its_user_when_it_drops_a_device(mgr, net):
    net.unreachable.add(A)
    await mgr.scan()
    net.removed.add(A)
    assert await mgr.scan(automatic=True)
    assert [e["user"] for e in _dropped(mgr)] == [manager_checks.SCHEDULE_USER]


@pytest.mark.parametrize("known", ["mac", "last_success"])
async def test_removed_device_that_answered_once_stays_listed(mgr, net, known):
    """One answer is enough to keep a removed device: its MAC address (also of a device whose
    check failed later on, e.g. at a missing password) or a successful check."""
    net.unreachable.add(A)
    await mgr.scan()
    mgr.devices[A][known] = "AABBCC00000A" if known == "mac" else 5
    net.removed.add(A)
    await mgr.scan()
    assert mgr.devices[A]["removed"] and not _dropped(mgr)
    await mgr.check_device(A)
    assert mgr.devices[A]["removed"] and not _dropped(mgr)


@pytest.mark.parametrize("work", ["installing", "status", "reloading", "restoring", "restarting", "password_actions",
                                  "setting_actions", "backup_job"])
async def test_never_reached_device_stays_while_something_runs_on_it(mgr, net, work):
    """Work on the device keeps it listed (marked removed); the check after it drops it."""
    net.unreachable.add(A)
    await mgr.scan()
    net.removed.add(A)
    ended = asyncio.Event()
    if work == "status":
        mgr.devices[A]["status"] = manager_core.STATUS_INSTALLING
    elif work == "backup_job":
        mgr.backup_job = {"finished": False}
    elif work in ("installing", "reloading", "restoring"):
        getattr(mgr, work).add(A)
    else:
        getattr(mgr, work)[A] = ended if work == "restarting" else 1
    assert mgr._drop_never_reached(A, "u") is False and mgr._drop_never_reached(A, "u", own_check=True) is False
    assert A in mgr.devices and not _dropped(mgr)
    if work == "status":
        mgr.devices[A]["status"] = manager_core.STATUS_ERROR
    elif work == "backup_job":
        mgr.backup_job = None
    else:
        getattr(mgr, work).clear()
    await mgr.scan()
    assert A not in mgr.devices and len(_dropped(mgr)) == 1


async def test_never_reached_device_stays_during_a_password_action(mgr, net):
    """The full check marks it removed meanwhile, like any other removed device."""
    net.unreachable.add(A)
    await mgr.scan()
    net.removed.add(A)
    mgr.password_actions[A] = 1
    await mgr.scan()
    assert mgr.devices[A]["removed"] and not _dropped(mgr)
    mgr.password_actions.clear()
    await mgr.scan()
    assert A not in mgr.devices


async def test_never_reached_device_stays_when_its_password_cannot_be_deleted(mgr, net, monkeypatch, caplog):
    """A write error of the stored passwords does not end the check: the device stays listed."""
    net.unreachable.add(A)
    await mgr.scan()
    net.removed.add(A)

    def full(_device_id, applied=False):
        raise ShellyError("disk full")

    monkeypatch.setattr(mgr.credentials, "remove", full)
    assert await mgr.scan()
    assert mgr.devices[A]["removed"] and not _dropped(mgr) and "disk full" in caplog.text
    assert mgr.last_check_failed is False


async def test_single_check_drops_a_never_reached_device(mgr, net):
    """The single check drops it as well, without an entry of a check and without a request
    to its last address; the reservation ends."""
    net.unreachable.add(A)
    await mgr.scan()
    net.removed.add(A)
    asked, checks = len(net.asked), sum(1 for e in mgr.events.entries if e["kind"] == "check")
    mgr.reserve_check("device", A)
    assert await mgr.check_device(A, user="bob") == {"status": None, "error": None}
    assert A not in mgr.devices and [e["user"] for e in _dropped(mgr)] == ["bob"]
    assert len(net.asked) == asked and sum(1 for e in mgr.events.entries if e["kind"] == "check") == checks
    assert mgr.device_checks == {} and mgr.activity == {}


async def test_dropped_device_leaves_the_schedules_and_default_passwords(mgr, net):
    """What other parts keep under the ID of the device goes with it, as with "Remove from
    list": the schedules that name it and the password of its default configuration."""
    net.unreachable.add(A)
    await mgr.scan()
    mgr.create_schedule(schedule_data(devices=[A, B]), "u")
    mgr.default_config_passwords.store(A, "Def-pass 1")
    net.removed.add(A)
    await mgr.scan(user="alice")
    assert A not in mgr.devices and mgr.schedules[0]["devices"] == [B]
    assert not mgr.default_config_passwords.has(A)
    changed = [e for e in mgr.events.entries if e["kind"] == "schedule"][-1]
    assert changed["event"] == "changed" and changed["user"] == "alice" and "Kitchen" in str(changed["changes"])


async def test_unknown_device_raises_keyerror(mgr):
    """Unknown device ID."""
    with pytest.raises(KeyError):
        await mgr.check_device("nope")


async def test_reservation_blocks_second_check(mgr, net):
    """A reserved single check refuses the full check and a second check of the same
    device until it ends; other devices can be checked at the same time."""
    await mgr.scan()
    net.gate = asyncio.Event()
    mgr.reserve_check("device", A)
    assert not mgr.checking and mgr.device_checks == {A: "queued"}
    assert mgr.activity[A] == manager_core.ACTIVITY_WAITING
    with pytest.raises(ShellyError):
        mgr.reserve_check("all")
    with pytest.raises(ShellyError):
        mgr.reserve_check("device", A)
    assert await mgr.scan() is False  # full check during a single one: refused
    task = asyncio.create_task(mgr.check_device(A))
    other = asyncio.create_task(mgr.check_device(B))
    await asyncio.sleep(0.05)
    assert mgr.device_checks == {A: "running", B: "running"} and mgr.progress is None
    assert mgr.activity[A] == manager_core.ACTIVITY_CHECKING
    assert mgr.busy == "Checking 2 devices"
    net.gate.set()
    await asyncio.gather(task, other)
    assert not mgr.checking and mgr.activity == {} and mgr.device_checks == {}


async def test_progress_counts_during_full_check(mgr, net):
    """Global progress: total, done and errors; the app checks up to CHECK_PARALLEL
    devices at once, so all three devices are being checked together."""
    net.gate = asyncio.Event()
    net.unreachable.add(B)
    task = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)
    p = mgr.progress
    assert p["kind"] == "all" and p["total"] == 3 and p["done"] == 0
    states = sorted(mgr.activity.values())
    assert states == ["checking", "checking", "checking"]
    net.gate.set()
    await task
    log = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert log["trigger"] == "scheduled" or log["trigger"] == "manual"


async def test_cancel_clears_activity(mgr, net):
    """App stop during a check: no device remains 'checking' and no progress remains."""
    net.gate = asyncio.Event()
    task = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)
    assert mgr.activity
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr.activity == {} and mgr.progress is None and not mgr.checking


async def test_full_check_waits_for_a_restart_from_the_app(mgr, net):
    """A device restarted from the app is checked by the full check only once the restart
    ended (the row keeps "Restarting" meanwhile); its single check is refused until then."""
    await mgr.scan()
    mgr.restarting[A] = asyncio.Event()
    with pytest.raises(ShellyError, match="restarting"):
        mgr.reserve_check("device", A)
    mgr.devices[A].pop("last_check")
    scan = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.2)  # the other devices are checked meanwhile
    assert not scan.done() and "last_check" not in mgr.devices[A] and "last_check" in mgr.devices[B]
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == A)["activity"] == "restarting"
    mgr.restarting.pop(A).set()
    await scan
    assert "last_check" in mgr.devices[A]


async def test_full_check_waits_for_a_restart_started_while_the_device_waits(mgr, net, monkeypatch):
    """A restart from the row of a device still waiting for its turn in the full check: the
    check reaches it only after the restart ended, the others go on meanwhile."""
    monkeypatch.setattr(manager_checks, "CHECK_PARALLEL", 1)
    await mgr.scan()
    for dev in mgr.devices.values():
        dev.pop("last_check", None)
    net.gate = asyncio.Event()
    scan = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)  # C (checked first, by name) holds the only slot, B and A wait for it
    assert mgr.activity.get(C) == manager_core.ACTIVITY_CHECKING
    assert mgr.activity.get(B) == manager_core.ACTIVITY_WAITING and mgr.edit_blocker(B) is None
    mgr.restarting[B] = asyncio.Event()  # restarted from its row meanwhile
    net.gate.set()
    await asyncio.sleep(0.2)  # B gives the slot back: A is checked meanwhile
    assert not scan.done() and "last_check" not in mgr.devices[B] and "last_check" in mgr.devices[A]
    mgr.restarting.pop(B).set()
    await scan
    assert "last_check" in mgr.devices[B]


async def test_check_waits_for_a_write_of_the_settings(mgr, net, monkeypatch):
    """While the settings of a device are written its single check is refused and the full
    check reads it only afterwards; the other devices are checked meanwhile."""
    await mgr.scan()
    started, go = asyncio.Event(), asyncio.Event()

    async def write(*_args):
        started.set()
        await go.wait()
        return False

    monkeypatch.setattr(shelly, "write_settings", write)
    change = asyncio.create_task(mgr.change_settings(A, {"eco": True}))
    await started.wait()
    with pytest.raises(ShellyError, match="Settings are being changed"):
        mgr.reserve_check("device", A)
    assert mgr.device_checks == {} and A not in mgr.activity
    for dev in mgr.devices.values():
        dev.pop("last_check", None)
    scan = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.2)
    assert not scan.done() and "last_check" not in mgr.devices[A]
    assert "last_check" in mgr.devices[B] and "last_check" in mgr.devices[C]
    go.set()
    await asyncio.wait_for(asyncio.gather(change, scan), 5)
    assert "last_check" in mgr.devices[A] and not mgr.setting_actions and not mgr._settings_ended


async def test_full_check_waits_for_settings_written_while_the_device_waits(mgr, net, monkeypatch):
    """A write that starts while the device waits for its slot: the slot is given back."""
    monkeypatch.setattr(manager_checks, "CHECK_PARALLEL", 1)
    await mgr.scan()
    for dev in mgr.devices.values():
        dev.pop("last_check", None)
    net.gate = asyncio.Event()
    scan = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)  # C holds the only slot
    mgr.setting_actions[B] = 1
    net.gate.set()
    await asyncio.sleep(0.2)
    assert not scan.done() and "last_check" not in mgr.devices[B] and "last_check" in mgr.devices[A]
    mgr.setting_actions.pop(B)
    mgr._settings_ended.pop(B).set()
    await asyncio.wait_for(scan, 5)
    assert "last_check" in mgr.devices[B]


async def test_check_goes_on_when_a_restart_never_ends(mgr, net, monkeypatch):
    """A restart whose end is never reported holds the check back at most RESTART_END_S."""
    monkeypatch.setattr(manager_core, "RESTART_END_S", 0.01)
    await mgr.scan()
    mgr.restarting[A] = asyncio.Event()
    mgr.devices[A].pop("last_check")
    await asyncio.wait_for(mgr.scan(), 2)
    assert "last_check" in mgr.devices[A]


async def test_cancel_during_download_leaves_no_file(mgr, net):
    """Cancelled download: device not 'ready', no firmware registered."""
    net.download_gate = asyncio.Event()
    task = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)
    assert manager_core.ACTIVITY_DOWNLOADING in mgr.activity.values()
    assert mgr.progress["phase"] == "download"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr.firmware == {} and mgr.activity == {}
    assert all(d.get("status") != manager_core.STATUS_READY for d in mgr.devices.values())


def changelog_page(mgr, versions=("1.5.0",)):
    """Replace the page fetch: every call is recorded and delivers these versions."""
    calls = []

    async def refresh(_session, gens, _pins):
        calls.append(set(gens))
        mgr.changelogs.data["2"] = {"fetched": 0, "versions": {
            v: {"date": "2026-10-01", "entries": [{"category": None, "text": f"Fix {v}", "models": []}]} for v in versions}}

    mgr.changelogs.refresh = refresh
    return calls


async def test_changelog_is_kept_with_the_firmware_and_requested_once(mgr, net):
    """The changelog of a provided firmware is stored with its store entry; a
    stored changelog is never requested again and is shown without the page."""
    calls = changelog_page(mgr)
    await mgr.scan()
    name = mgr.devices[A]["file"]
    assert calls == [{2}] and mgr.firmware[name]["changelog"]["entries"][0]["text"] == "Fix 1.5.0"
    await mgr.scan()
    await mgr.check_device(A)
    assert calls == [{2}]
    mgr.changelogs.data.clear()
    assert [v["version"] for v in mgr.changelog_for(A)] == ["1.5.0"]
    assert mgr.firmware_list()[0]["changelog"] is True  # list: flag only, the text is fetched on demand


async def test_changelog_pages_have_a_time_limit_in_the_check(mgr, net, monkeypatch, caplog):
    """A changelog page that is not read within CHANGELOG_TIMEOUT_S (here: never delivered)
    does not hold the full check: it is logged like a failed page and the check finishes
    without the changelog; the next check asks again."""
    del mgr.changelogs.refresh  # the real page refresh
    pages = []

    async def never(_session, url, _pins, _max):
        pages.append(url)
        await asyncio.Event().wait()

    monkeypatch.setattr(changelog, "fetch_cloud_text", never)
    monkeypatch.setattr(manager_checks, "CHANGELOG_TIMEOUT_S", 0.05)
    with caplog.at_level(logging.WARNING, logger="sfm.manager"):
        await asyncio.wait_for(mgr.scan(), 5)
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_READY and "changelog" not in mgr.firmware[dev["file"]]
    assert pages == [changelog.SOURCES[2]] and not mgr.checking and mgr.progress is None
    assert any("Changelog not available: no page read within" in r.getMessage() for r in caplog.records)
    await asyncio.wait_for(mgr.scan(), 5)
    assert len(pages) == 2


async def test_changelog_page_requested_only_for_provided_firmware_without_one(mgr, net):
    """No update provided: no request. A version the page does not list stays
    without changelog and is asked for again (the hourly limit is in Changelogs)."""
    calls = changelog_page(mgr, versions=("1.4.0",))
    for device in (A, C):
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")
    await mgr.scan()
    assert calls == []
    net.devices[A] = (*net.devices[A][:2], "1.4.0", "1.5.0")
    await mgr.scan()
    await mgr.check_device(A)
    assert calls == [{2}, {2}] and "changelog" not in mgr.firmware[mgr.devices[A]["file"]]


async def test_fetched_page_fills_all_stored_firmware_without_changelog(mgr, net):
    """A page that is fetched anyway also serves the other stored versions (no
    extra request); versions between installed and offered come from that page."""
    older, _ = store(mgr, "Plus1", "1.3.0")
    calls = changelog_page(mgr, versions=("1.5.0", "1.4.5", "1.3.0"))
    await mgr.scan()
    assert calls == [{2}] and mgr.firmware[older]["changelog"]["entries"][0]["text"] == "Fix 1.3.0"
    assert [v["version"] for v in mgr.changelog_for(A)] == ["1.5.0", "1.4.5"]


def _foreign_pending():
    """Unfinished tasks other than the running test itself."""
    current = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not current and not t.done()]


async def _download_running(mgr):
    """Wait (at most 2 s) until a shared download task runs; a busy test run may need longer
    than a fixed short pause to get there."""
    for _ in range(200):
        if mgr._provisions:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no shared download task started")


async def test_cancelled_check_leaves_no_running_download(mgr, net):
    """App stop during a download: the shared download task is cancelled too."""
    net.download_gate = asyncio.Event()  # the download never finishes on its own
    task = asyncio.create_task(mgr.scan())
    await _download_running(mgr)  # a shared download task is running
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr._provisions == {}
    assert _foreign_pending() == []


async def test_cancelled_single_check_leaves_no_running_download(mgr, net):
    """Same for the single-device check."""
    await mgr.scan()  # device known
    for name in list(mgr.firmware):  # force a new download (a provided file
        (data_paths.FW_DIR / name).unlink()  # cannot be deleted in the UI, remove it directly)
    mgr.firmware.clear()
    net.download_gate = asyncio.Event()
    mgr.reserve_check("device", A)
    task = asyncio.create_task(mgr.check_device(A))
    await _download_running(mgr)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr._provisions == {}
    assert _foreign_pending() == []


def _forget_downloads(mgr, net):
    """Remove all stored files so the next check downloads again (a provided file
    cannot be deleted in the UI, remove it directly)."""
    for name in list(mgr.firmware):
        (data_paths.FW_DIR / name).unlink()
    mgr.firmware.clear()
    net.downloads = 0


async def test_parallel_single_checks_share_one_download(mgr, net):
    """Single-device checks of two devices with the same firmware ID and offered
    version download the file once: the second check waits for the running download
    (shown as downloading for both) and provides the same file."""
    await mgr.scan()  # devices known
    _forget_downloads(mgr, net)
    net.download_gate = asyncio.Event()
    mgr.reserve_check("device", A)
    first = asyncio.create_task(mgr.check_device(A, user="alice"))
    await asyncio.sleep(0.05)
    mgr.reserve_check("device", C)
    second = asyncio.create_task(mgr.check_device(C, user="bob"))
    await asyncio.sleep(0.05)
    assert net.downloads == 1
    assert mgr.activity == {A: manager_core.ACTIVITY_DOWNLOADING, C: manager_core.ACTIVITY_DOWNLOADING}
    net.download_gate.set()
    assert (await first)["status"] == (await second)["status"] == manager_core.STATUS_READY
    assert net.downloads == 1
    assert mgr.devices[A]["file"] == mgr.devices[C]["file"] and mgr.devices[A]["file"] in mgr.firmware
    assert {mgr.devices[d]["offer_source"] for d in (A, C)} == {"manufacturer"}
    downloads = [e for e in mgr.events.entries if e["kind"] == "download"]
    assert downloads[-1]["user"] == "alice"  # one entry, user of the check that started it
    assert len(downloads) == 2  # the first one is from the full check above
    assert mgr._provisions == {} and mgr._provision_waiters == {} and mgr._fetching == set()
    assert mgr.activity == {}


async def test_offers_of_different_files_are_not_shared(mgr, net):
    """Two offers with the same firmware ID and version that name different files are provided
    by a task each: no device gets a file its own offer does not name. The same file is
    provided once."""
    await mgr.scan()
    provided = []

    async def provide(fw_key, _device_id, _dev, _info, offer):
        provided.append(fw_key)
        await asyncio.sleep(0.01)
        return offer["url"], "sha", 1

    mgr._provide = provide
    info = {"type": "Plus1", "gen": 2}
    one, two = (f"https://fwcdn.shelly.cloud/gen2/Plus1/{c * 64}" for c in "ab")
    offers = [{"version": "1.5.0", "url": url} for url in (one, two, one, "http://x/a.zip", "http://x/b.zip")]
    results = await asyncio.gather(*(mgr._shared_provide(A, mgr.devices[A], info, offer) for offer in offers))
    assert [r[0] for r in results] == [o["url"] for o in offers]
    assert [key[2] for key in provided] == ["a" * 64, "b" * 64, "http://x/a.zip", "http://x/b.zip"]
    assert mgr._provisions == {} and mgr._provision_waiters == {}


async def test_single_check_after_shared_download_uses_stored_file(mgr, net):
    """A single-device check started after the download of the same firmware ended
    uses the stored file instead of downloading it again."""
    await mgr.scan()
    _forget_downloads(mgr, net)
    await mgr.check_device(A)
    await mgr.check_device(C)
    assert net.downloads == 1
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY
    assert mgr.devices[C]["file"] == mgr.devices[A]["file"]


async def test_failed_shared_download_fails_all_waiting_checks(mgr, net, monkeypatch):
    """A failed shared download is an error for every check waiting for it (no
    retries); the next check starts a new download."""
    await mgr.scan()
    _forget_downloads(mgr, net)
    gate = asyncio.Event()
    calls = 0

    async def failing(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        await gate.wait()
        raise ShellyError("Download failed")

    monkeypatch.setattr(shelly_cloud, "download_firmware", failing)
    mgr.reserve_check("device", A)
    first = asyncio.create_task(mgr.check_device(A))
    await asyncio.sleep(0.05)
    mgr.reserve_check("device", C)
    second = asyncio.create_task(mgr.check_device(C))
    await asyncio.sleep(0.05)
    gate.set()
    await first
    await second
    assert calls == 1
    assert mgr.devices[A]["status"] == mgr.devices[C]["status"] == manager_core.STATUS_ERROR
    assert mgr._provisions == {} and mgr._provision_waiters == {} and mgr._fetching == set()
    await mgr.check_device(A)
    assert calls == 2


async def test_cancelled_check_cancels_shared_offer_task(mgr, net, monkeypatch):
    """Two devices of one type wait for one shared offer task; cancelling the check
    leaves no task running (the shared offer task is cancelled as well)."""
    gate = asyncio.Event()

    async def slow_offer(*_args, **_kwargs):
        await gate.wait()

    monkeypatch.setattr(shelly_cloud, "fetch_offer", slow_offer)
    task = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current and t is not task and not t.done()]
    assert pending  # device tasks and the shared offer task are running
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [t for t in asyncio.all_tasks() if t is not current and not t.done()] == []


async def test_ignored_device_not_contacted_and_stays_registered(mgr, net):
    """Ignored: no device request, known update kept, not 'unregistered'."""
    await mgr.scan()
    mgr.set_ignored(A, True)
    calls = net.info_calls
    net.devices[A] = ("Kitchen renamed", *net.devices[A][1:])
    await mgr.scan()
    assert net.info_calls == calls + 2  # only B and C
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_READY and dev["name"] == "Kitchen renamed"
    check = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert check["devices"] == 2
    # Named in the entry and counted in the result, but no finding (severity unchanged)
    assert check["ignored"] == ["Kitchen renamed"] and check["result"].endswith(", 1 ignored")
    assert all(f.get("device") != "Kitchen renamed" for f in check["findings"])
    await mgr.check_device(A)  # explicit single-device check stays possible
    assert net.info_calls == calls + 3
    mgr.set_ignored(A, False)
    assert "ignored" not in mgr.devices[A] and net.info_calls == calls + 3  # resume sends nothing


async def test_reload_device_reads_only_the_device(mgr, net):
    """No offer/download/changelog call, offer and check time kept."""
    await mgr.scan()
    dev = mgr.devices[A]
    before = {k: dev.get(k) for k in ("last_check", "last_success", "offer_version", "status")}
    offers, downloads = net.offer_calls, net.downloads
    net.settings_calls.clear()
    result = await mgr.reload_device(A)
    assert result == {"warning": None}
    assert net.offer_calls == offers and net.downloads == downloads
    assert {k: dev.get(k) for k in before} == before and dev["info_refreshed"]
    assert net.settings_calls == [True]  # extended status read
    # Version reached the known offer (e.g. updated in the Shelly app): up to date
    net.devices[A] = (*net.devices[A][:2], "1.5.0", "1.5.0")
    await mgr.reload_device(A)
    assert dev["status"] == manager_core.STATUS_CURRENT and dev["last_update"] and net.offer_calls == offers


async def test_reload_partial_failure_and_locks(mgr, net):
    """A failed status read is a warning with unknown state; refused during a check."""
    await mgr.scan()
    net.settings_error = shelly.AuthError("The Shelly rejected the password")
    result = await mgr.reload_device(B)
    assert "rejected" in result["warning"] and mgr.devices[B]["settings_error"]["severity"] == "error"
    net.gate = asyncio.Event()
    task = asyncio.create_task(mgr.scan())
    await asyncio.sleep(0.05)
    with pytest.raises(shelly.ShellyError):
        await mgr.reload_device(B)
    net.gate.set()
    await task


async def test_parallel_check_is_bounded_and_single_flight(mgr, net, monkeypatch):
    """At most CHECK_PARALLEL devices at once; one offer and one download per firmware."""
    for i in range(10):
        # own device ID and MAC address each (the last digit), as real Shellys
        net.devices[f"{i + 1:031x}{i:x}"] = (f"Dev {i}", f"192.168.1.{50 + i}", "1.4.0", "1.5.0")
    running, peak = 0, 0
    original = shelly.device_info

    async def counting(*args, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        try:
            return await original(*args, **kwargs)
        finally:
            running -= 1

    monkeypatch.setattr(shelly, "device_info", counting)
    assert await mgr.scan()
    assert peak == manager_checks.CHECK_PARALLEL
    assert net.offer_calls == 2 and net.downloads == 1  # 1.4.0 and 1.5.0 installed
    ready = [d for d in mgr.devices.values() if d["status"] == manager_core.STATUS_READY]
    assert len(ready) == 12
    # Devices reached after the download get the same manufacturer offer – a
    # file downloaded by this check is not labelled as "from the store"
    assert {d["offer_source"] for d in ready} == {"manufacturer"} and all(d["source_url"] for d in ready)


async def test_check_severity_levels(mgr, net):
    """Unreachable = warning, auth failure = error; entry gets the worst level."""
    net.unreachable.add(B)
    await mgr.scan()
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert entry["severity"] == "warning" and entry["ok"] and entry["warnings"] == 1
    assert {f["severity"] for f in entry["findings"]} == {"success", "warning"}
    net.unreachable.clear()
    net.settings_error = shelly.AuthError("The Shelly requires a password")
    await mgr.scan()
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert entry["severity"] == "error" and not entry["ok"] and entry["errors"] == 3
    assert "0 warning(s), 3 error(s)" in entry["result"]


async def test_missing_password_fails_the_check_of_the_device(mgr, net):
    """A device that needs a password the app does not have: the row shows the error
    the log shows (not "up to date"), and the log names it once per device."""
    net.settings_error = shelly.AuthError("The Shelly requires a password")
    assert await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["error_level"] == "error"
    assert "requires a password" in dev["message"] and dev["settings_error"]["severity"] == "error"
    assert not dev["unreachable"] and "last_success" not in dev and dev.get("file") is None
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert {f["device"] for f in entry["findings"] if f["severity"] == "error"} == {"Kitchen", "Hall", "Garage"}
    assert not any(str(f.get("error", "")).startswith("Device status") for f in entry["findings"])
    # Password stored, next check: the update is provided again
    net.settings_error = None
    assert await mgr.scan()
    assert dev["status"] == manager_core.STATUS_READY and "settings_error" not in dev


# SHA-256 of the certificates the HTTPS test devices present (the second one: a changed certificate)
CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))
HALL_HTTPS = "https://192.168.1.11:443"


async def test_device_that_requires_https_switches_to_https(mgr, net, monkeypatch):
    """A Shelly that redirects plain HTTP to HTTPS: the check switches it to its https
    origin at once and asks there once more; without a trusted certificate it is an error
    with the text (not "Not reachable", in Attention, no Install), and the certificate it
    presents is kept. Later checks stay on HTTPS while Home Assistant still reports http
    at the same IP (no redirect round trip); the other devices are not affected."""
    net.https[B] = CERT_ONE
    asked = []
    real = shelly.device_info

    async def device_info(session, origin, *args, **kwargs):
        asked.append(origin)
        return await real(session, origin, *args, **kwargs)

    monkeypatch.setattr(shelly, "device_info", device_info)
    assert await mgr.scan()
    hall = mgr.devices[B]
    assert hall["origin"] == HALL_HTTPS and asked.count("http://192.168.1.11") == 1 and asked.count(HALL_HTTPS) == 1
    assert hall["status"] == manager_core.STATUS_ERROR and hall["error_level"] == "error"
    assert hall["message"] == shelly.CERT_UNTRUSTED and hall["unreachable"] is False
    assert hall["tls_seen"]["sha256"] == CERT_ONE.hex() and hall["tls_seen"]["issuer"] == "CN=shelly, O=Allterco"
    assert "tls" not in hall and manager_core.cert_state(hall) == manager_core.CERT_STATE_UNTRUSTED
    assert manager_core.section_of(hall) == manager_core.SECTION_ATTENTION
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert entry["severity"] == "error" and entry["errors"] == 1
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == B)
    assert view["cert"] == {
        "state": "untrusted", "sha256": None, "since": None, "origin": None, "issuer": None,
        "seen": {"sha256": ":".join(f"{b:02X}" for b in CERT_ONE), "issuer": "CN=shelly, O=Allterco",
                 "not_before": "2025-01-01", "not_after": "2035-01-01"},
    }
    assert view["web_url"] == "https://192.168.1.11/" and view["ip"] == "192.168.1.11"
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == A)["cert"] is None
    asked.clear()
    await mgr.check_device(B)
    assert asked == [HALL_HTTPS] and hall["origin"] == HALL_HTTPS  # no redirect round trip


async def test_trusted_https_device_is_checked_and_follows_its_ip(mgr, net):
    """Trusted certificate: the check succeeds over HTTPS and drops the certificate of the
    failed attempt; a new IP (Home Assistant reports http there) switches to HTTPS at the
    new address, and the pin follows the device (the old address loses it)."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    cert = await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    assert cert["state"] == "trusted" and cert["seen"] is None and cert["since"]
    hall = mgr.devices[B]
    await mgr.check_device(B)
    assert hall["status"] == manager_core.STATUS_CURRENT and "tls_seen" not in hall
    assert manager_core.section_of(hall) == manager_core.SECTION_UP_TO_DATE
    net.devices[B] = ("Hall", "192.168.1.31", "1.5.0", "1.5.0")
    await mgr.check_device(B)
    assert hall["origin"] == "https://192.168.1.31:443" and hall["status"] == manager_core.STATUS_CURRENT
    assert device_tls.pin_for("https://192.168.1.31:443") and device_tls.pin_for(HALL_HTTPS) is None


async def test_changed_certificate_is_an_error_not_unreachable(mgr, net):
    """A trusted device that presents another certificate: an error with the text, the
    presented certificate kept (state "changed", Attention), never "Not reachable" and
    never "asleep" for a battery device. A changed certificate from the settings read fails
    the check as well."""
    net.https[B] = CERT_ONE
    net.battery.add(B)
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)
    hall = mgr.devices[B]
    assert hall["battery"] is True and hall["status"] == manager_core.STATUS_CURRENT
    net.https[B] = CERT_TWO
    await mgr.check_device(B)
    assert hall["status"] == manager_core.STATUS_ERROR and hall["message"] == shelly.CERT_CHANGED
    assert hall["error_level"] == "error" and hall["unreachable"] is False
    assert hall["tls_seen"]["sha256"] == CERT_TWO.hex() and hall["tls"]["sha256"] == CERT_ONE.hex()
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_CHANGED
    assert manager_core.section_of(hall) == manager_core.SECTION_ATTENTION
    net.settings_error = shelly.CertificateChangedError(shelly.CERT_CHANGED)
    await mgr.check_device(A)
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] == shelly.CERT_CHANGED
    assert dev["settings_error"]["severity"] == "error" and not dev["unreachable"]


async def test_changed_certificate_without_a_readable_certificate_keeps_the_handshake_digest(mgr, net, monkeypatch):
    """The certificate cannot be read after a changed one: the digest of the handshake is kept."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    net.https[B] = CERT_TWO

    async def unreadable(_ip, _port=443):
        raise TimeoutError

    monkeypatch.setattr(device_tls, "read_certificate", unreadable)
    await mgr.check_device(B)
    seen = mgr.devices[B]["tls_seen"]
    assert seen["sha256"] == CERT_TWO.hex() and seen["issuer"] is None and seen["not_after"] is None


async def test_removed_https_device_counts_as_reachable(mgr, net):
    """A removed device at its stored https origin answers the handshake with an untrusted
    certificate: still reachable. It answered, so it stays listed although the app never
    learned its MAC address."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    assert "mac" not in mgr.devices[B] and "last_success" not in mgr.devices[B]
    net.removed.add(B)
    await mgr.scan()
    assert mgr.devices[B]["removed_reachable"] is True


async def test_check_ranks_the_pins_after_the_removed_marker_changed(mgr, net):
    """A device back in Home Assistant wins its origin again at once: the pin registry is
    rebuilt after the marker removed changed, so its check runs under its own pin."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    mgr.devices["0" * 31 + "f"] = {"name": "Old", "origin": HALL_HTTPS, "tls": {"sha256": CERT_TWO.hex(), "since": "2020-01-01"}}
    mgr.devices[B]["removed"] = 5
    mgr._rebuild_pins()
    assert device_tls.pin_for(HALL_HTTPS).digests == {CERT_TWO}
    await mgr.check_device(B)
    hall = mgr.devices[B]
    assert "removed" not in hall and hall["status"] == manager_core.STATUS_CURRENT
    assert device_tls.pin_for(HALL_HTTPS).digests == {CERT_ONE}


async def test_successful_pinned_request_drops_the_changed_certificate(mgr, net):
    """The pinned certificate is presented again: any request that succeeds with the pin
    (here Reload Device Info) drops the certificate of the failed attempt, so the state is
    trusted again (no Attention, installs not blocked)."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)
    net.https[B] = CERT_TWO
    await mgr.check_device(B)
    hall = mgr.devices[B]
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_CHANGED
    net.https[B] = CERT_ONE
    await mgr.reload_device(B)
    assert "tls_seen" not in hall and manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED
    assert mgr.install_blocker(B) != manager_core.BLOCK_CERTIFICATE


async def test_device_that_leaves_the_list_while_its_certificate_is_read_is_not_trusted(mgr, net, monkeypatch):
    """"Remove from list" is refused while the certificate of the device is being trusted;
    a device that leaves the list anyway (merged meanwhile) gets no pin and no log entry,
    and no check can be reserved for it (it would never end)."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    mgr._mark_removed(mgr.devices[B])
    real = device_tls.read_certificate
    refused, left = [], {}

    async def read_certificate(ip, port=443):
        try:
            mgr.forget_device(B, confirm=True)
        except ShellyError as err:
            refused.append(str(err))
        left["dev"] = mgr.devices.pop(B)
        return await real(ip, port)

    monkeypatch.setattr(device_tls, "read_certificate", read_certificate)
    with pytest.raises(ShellyError, match=f"^{manager_checks.CERT_SKIP_UNKNOWN}$"):
        await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    assert refused == [manager_core.CERT_TRUSTING] and "tls" not in left["dev"]
    assert not any(e.get("action") == "certificate_trusted" for e in mgr.events.entries)
    with pytest.raises(ShellyError, match="^Unknown device$"):
        mgr.reserve_check("device", B)
    assert B not in mgr.device_checks and mgr.scan_blocker() is None


async def test_trust_of_a_certificate_changed_since_the_last_request_needs_the_tick(mgr, net):
    """The pinned device presents another certificate, but no request noticed it yet (state
    trusted): replacing the pin still needs the acknowledgement; the certificate is kept."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    hall = mgr.devices[B]
    net.https[B] = CERT_TWO
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED
    with pytest.raises(ValueError, match=f"^{manager_checks.CERT_UNCONFIRMED}$"):
        await mgr.trust_certificate(B, CERT_TWO.hex(), user="u")
    assert hall["tls"]["sha256"] == CERT_ONE.hex() and hall["tls_seen"]["sha256"] == CERT_TWO.hex()
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_CHANGED
    await mgr.trust_certificate(B, CERT_TWO.hex(), acknowledged=True, user="u")
    assert hall["tls"]["sha256"] == CERT_TWO.hex() and "tls_seen" not in hall


async def test_trust_refused_when_a_check_moved_the_device_meanwhile(mgr, net, monkeypatch):
    """A check that ends while the certificate is read and moves the device to another
    address: the certificate read at the old address is not pinned."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    hall = mgr.devices[B]
    real = device_tls.read_certificate

    async def read_certificate(ip, port=443):
        hall["origin"] = "https://192.168.1.99:443"
        return await real(ip, port)

    monkeypatch.setattr(device_tls, "read_certificate", read_certificate)
    with pytest.raises(ShellyError, match=f"^{manager_checks.HTTP_CHECKED_MEANWHILE}$"):
        await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    assert "tls" not in hall


async def test_https_required_from_the_settings_read_fails_the_check(mgr, net):
    """A redirect to HTTPS from the settings read fails the check like a missing password."""
    net.settings_error = shelly.HttpsRequiredError(shelly.HTTPS_REQUIRED)
    assert await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] == shelly.HTTPS_REQUIRED
    assert dev["settings_error"]["severity"] == "error" and not dev["unreachable"]


async def test_sign_in_block_fails_the_check_as_an_error(mgr, net):
    """A Shelly that still blocks sign-ins after the one short wait: an error of the device
    (red, like a refused password) with the block text, not a "settings unknown" warning."""
    text = "The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again"
    net.settings_error = shelly.AuthBlockedError(text)
    assert await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["error_level"] == "error" and dev["message"] == text
    assert dev["settings_error"] == {"message": text, "severity": "error"} and not dev["unreachable"]


# ---------------------------------------------------------------- Unexpected errors stay with their device


async def test_unexpected_error_of_one_device_does_not_stop_the_check(mgr, net, monkeypatch):
    """A device whose answer no code path expects is an error of this device only:
    the other devices of the full check get their result."""
    real = shelly.device_info

    async def device_info(session, origin, *args, **kwargs):
        if origin == "http://192.168.1.11":  # Hall
            raise AttributeError("'str' object has no attribute 'get'")
        return await real(session, origin, *args, **kwargs)

    monkeypatch.setattr(shelly, "device_info", device_info)
    assert await mgr.scan(user="u")
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY
    hall = mgr.devices[B]
    assert hall["status"] == manager_core.STATUS_ERROR and hall["error_level"] == "error"
    assert "Unexpected error (AttributeError" in hall["message"] and "last_success" not in hall
    [check] = [e for e in mgr.events.entries if e["kind"] == "check"]
    assert check["devices"] == 3 and "TaskGroup" not in str(check)
    assert mgr.progress is None and mgr.activity == {} and not mgr.checking


async def test_unexpected_error_while_reading_settings_keeps_the_firmware_check(mgr, net):
    """Settings of an unexpected shape: the values are marked unknown, the firmware
    check of the device still completes."""
    net.settings_error = TypeError("can only concatenate list (not \"dict\") to list")
    assert await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_READY
    assert dev["settings_error"]["severity"] == "error" and "TypeError" in dev["settings_error"]["message"]


def _entry(device_id, via=None, domain="shelly"):
    """Registry entry of the given integration, optionally connected via another device."""
    return {"id": device_id, "name": device_id, "identifiers": [[domain, device_id]], "via_device_id": via}


async def test_shelly_via_router_is_listed_and_keeps_its_data(mgr):
    """A Shelly connected via a router or another integration is a main device: it is
    listed and its stored data stays."""
    mgr.devices["s1"] = {"name": "s1"}
    entries = mgr._shelly_entries([_entry("router", domain="fritz"), _entry("s1", via="router")])
    assert list(entries) == ["s1"]
    assert "s1" in mgr.devices


async def test_shelly_via_shelly_gateway_is_hidden_and_cleaned(mgr):
    """A sub-device behind a Shelly gateway is not listed; its stored data is removed,
    the gateway itself stays."""
    mgr.devices["blu"] = {"name": "blu"}
    entries = mgr._shelly_entries([_entry("gw"), _entry("blu", via="gw")])
    assert list(entries) == ["gw"]
    assert "blu" not in mgr.devices


def _child(device_id, parent, channel=0):
    """Child device entry of Home Assistant for one channel of a multi-channel Shelly, in
    the form of the device registry list: parent_device_id, no via_device_id, no
    connections and no configuration_url."""
    return {"id": device_id, "name": f"{parent} channel {channel}", "identifiers": [["shelly", f"aabbcc-switch:{channel}"]],
            "parent_device_id": parent, "area_id": "bath", "disabled_by": None}


async def test_child_devices_of_a_shelly_are_hidden_and_cleaned(mgr):
    """Child devices (channels of a multi-channel Shelly, parent_device_id) are not
    listed; stored data and passwords of such entries are removed, the parent stays."""
    for i in ("c0", "c1"):
        mgr.devices[i] = {"name": i, "status": manager_core.STATUS_ERROR}
        mgr.credentials.store(i, mgr.credentials.candidate(1, None, "secret-pw"))
    entries = mgr._shelly_entries([_child("c0", "gw"), _child("c1", "gw", 1), _entry("gw")])
    assert list(entries) == ["gw"]
    assert "c0" not in mgr.devices and "c1" not in mgr.devices
    assert not mgr.credentials.has_device_password("c0") and not mgr.credentials.has_device_password("c1")


async def test_shelly_with_a_parent_of_another_integration_is_listed(mgr):
    """A parent_device_id that points to no Shelly does not make a sub-device."""
    mgr.devices["s1"] = {"name": "s1"}
    entries = mgr._shelly_entries([_entry("hub", domain="fritz"), {**_entry("s1"), "parent_device_id": "hub"}])
    assert list(entries) == ["s1"]
    assert "s1" in mgr.devices


async def test_single_check_of_a_stale_child_device_drops_it_silently(mgr, net):
    """Check on a stored child device entry: it is dropped without contacting a device,
    without a "removed" finding and without a log entry."""
    net.extra_registry = [_child("c0", A)]
    mgr.devices["c0"] = {"name": "c0", "status": manager_core.STATUS_ERROR}
    logged = len(mgr.events.entries)
    assert await mgr.check_device("c0") == {"status": None, "error": None}
    assert "c0" not in mgr.devices and "c0" not in mgr.device_checks
    assert len(mgr.events.entries) == logged


async def test_reserved_check_of_a_device_removed_before_start_is_released(mgr):
    """Single-device check reserved, then the device vanishes before the task starts (a running
    check dropped it as a sub-device): the reservation is released, the full check is not blocked."""
    mgr.devices["c1"] = {"name": "c1", "status": manager_core.STATUS_ERROR}
    mgr.reserve_check("device", "c1")
    mgr.devices.pop("c1")
    with pytest.raises(KeyError):
        await mgr.check_device("c1")
    assert "c1" not in mgr.device_checks and "c1" not in mgr.activity
    assert mgr.scan_blocker() is None


async def test_full_check_skips_child_devices(mgr, net):
    """Full check with child devices of a listed Shelly: they are neither checked nor
    counted, cause no error and are no other Shelly; stale entries of them vanish."""
    net.extra_registry = [_child("c0", A), _child("c1", A, 1)]
    mgr.devices["c0"] = {"name": "c0", "status": manager_core.STATUS_ERROR}
    await mgr.scan()
    assert "c0" not in mgr.devices and "c1" not in mgr.devices
    assert mgr.listing["listed"] == 3 and mgr.listing["missing"] == []
    assert all(o["id"] not in ("c0", "c1") for o in mgr.others)
    assert all(dev.get("status") != manager_core.STATUS_ERROR for dev in mgr.devices.values())


# ---------------------------------------------------------------- Removed devices, other Shellys, battery hint of HA


async def test_full_check_keeps_removed_devices_and_only_tests_them(mgr, net):
    """A device that left the registry stays listed as removed: the full check only
    tests whether it answers (warning finding), drops its Ignored mark and keeps its
    last result; not reachable: error finding. Back in the registry: the marker ends,
    the stored data stays and the device is checked again."""
    await mgr.scan()
    mgr.set_ignored(C, True)
    net.removed.add(C)
    settings_before = len(net.settings_calls)
    await mgr.scan()
    dev = mgr.devices[C]
    assert dev["removed"] and dev["removed_reachable"] is True and "ignored" not in dev
    assert dev["status"] == manager_core.STATUS_READY and manager_core.section_of(dev) == manager_core.SECTION_REMOVED
    assert len(net.settings_calls) == settings_before + 2  # A and B only: C was only reached
    check = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert check["devices"] == 2 and check["result"].endswith(", 1 removed")
    [finding] = [f for f in check["findings"] if f.get("removed")]
    assert finding["severity"] == "warning" and finding["device"] == "Garage"
    assert mgr.activity == {} and mgr.progress is None
    with pytest.raises(ValueError):
        mgr.set_ignored(C, True)  # a removed device cannot be ignored
    net.unreachable.add(C)
    await mgr.scan()
    check = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert dev["removed_reachable"] is False and check["severity"] == "error"
    net.unreachable.discard(C)
    net.removed.discard(C)
    await mgr.scan()
    assert "removed" not in dev and "removed_reachable" not in dev and dev["last_success"]
    assert manager_core.section_of(dev) == manager_core.SECTION_UPDATES


async def test_removed_device_added_again_keeps_its_data(mgr, net):
    """Added to Home Assistant again, the Shelly gets a new device ID: the stored entry,
    the stored password and the stored password of its default configuration (sealed
    again under the new ID) move to it when the MAC address matches."""
    await mgr.scan()
    mgr.credentials.entries[C] = {"gen": 2, "realm": "shelly-c", "ha1": "0" * 64}
    mgr.default_config_passwords.store(C, "Def-pass 1")
    mgr.devices[C]["last_update"] = 123
    net.removed.add(C)
    new = "0" * 31 + "d"  # removed and added again between two checks
    net.extra_registry.append({"id": new, "name": "Garage", "identifiers": [["shelly", new]],
                               "configuration_url": "http://192.168.1.12/",
                               "connections": [["mac", "aa:bb:cc:00:00:0c"]]})
    await mgr.scan()
    assert C not in mgr.devices and new in mgr.devices
    dev = mgr.devices[new]
    assert dev["last_update"] == 123 and "removed" not in dev and dev["status"] == manager_core.STATUS_READY
    assert C not in mgr.credentials.entries and mgr.credentials.entries[new]["realm"] == "shelly-c"
    assert not mgr.default_config_passwords.has(C) and mgr.default_config_passwords.get(new) == "Def-pass 1"
    mgr.default_config_passwords.store(C, "Def-pass 2")  # an ID no longer listed (left over)
    mgr.options.update(default_config_manage=True, default_config_passwords_store=True)
    await mgr.start_timetable()
    assert not mgr.default_config_passwords.has(C) and mgr.default_config_passwords.has(new)


async def test_removed_device_added_again_waits_for_a_password_action(mgr, net):
    """While a password action runs on the former entry nothing moves and the new entry is not
    listed as a second device; the next full check moves the data and the new password."""
    await mgr.scan()
    mgr.devices[C]["last_update"] = 123
    net.removed.add(C)
    new = "0" * 31 + "d"
    net.extra_registry.append({"id": new, "name": "Garage", "identifiers": [["shelly", new]],
                               "configuration_url": "http://192.168.1.12/",
                               "connections": [["mac", "aa:bb:cc:00:00:0c"]]})
    mgr.password_actions[C] = 1
    await mgr.scan()
    assert new not in mgr.devices and mgr.devices[C]["removed"] and mgr.devices[C]["last_update"] == 123
    mgr.credentials.entries[C] = {"gen": 2, "realm": "shelly-c", "ha1": "0" * 64}  # its result
    mgr.password_actions.clear()
    await mgr.scan()
    assert C not in mgr.devices and mgr.devices[new]["last_update"] == 123 and "removed" not in mgr.devices[new]
    assert C not in mgr.credentials.entries and mgr.credentials.entries[new]["realm"] == "shelly-c"


def schedule_data(**fields):
    """Valid user input of a schedule (as in test_timetable)."""
    return {"name": "Night restart", "action": "restart", "time": "03:00", "repeat": {"kind": "daily"},
            "devices": "all", "pause": 0, **fields}


def _second_entry(net, of, new, name="Garage", ip="192.168.1.12", modified=None):
    """A second registry entry of the same Shelly (same MAC address, own device ID)."""
    entry = {"id": new, "name": name, "identifiers": [["shelly", new]], "configuration_url": f"http://{ip}/",
             "connections": [["mac", f"AA-BB-CC-00-00-0{of[-1]}".lower()]]}
    if modified is not None:
        entry["modified_at"] = modified
    net.extra_registry.append(entry)


async def test_second_registry_entry_of_a_listed_shelly_is_merged(mgr, net, caplog):
    """Home Assistant lists a Shelly twice (same MAC, two device IDs). The app
    lists it once: the entry it already lists stays with its data, password and schedules,
    the second one is neither listed nor checked nor marked removed; noted in the app log only."""
    await mgr.scan()
    mgr.credentials.entries[C] = {"gen": 2, "realm": "shelly-c", "ha1": "0" * 64}
    item = mgr.create_schedule(schedule_data(devices=[C]), "alice")
    second = "0" * 31 + "e"
    _second_entry(net, C, second, modified=9e9)  # changed later in HA: the listed entry still wins
    events = len(mgr.events.entries)
    with caplog.at_level(logging.INFO, logger="sfm.manager"):
        await mgr.scan()
    assert C in mgr.devices and second not in mgr.devices and "removed" not in mgr.devices[C]
    assert mgr.credentials.entries[C]["realm"] == "shelly-c" and item["devices"] == [C]
    assert [d["id"] for d in mgr.public_state()["devices"]].count(C) == 1
    assert sum("lists this Shelly twice" in r.getMessage() for r in caplog.records) == 0  # nothing listed was dropped
    assert not any("twice" in json.dumps(e) for e in mgr.events.entries[events:])  # no Logs tab entry
    await mgr.check_device(C, "u")
    assert second not in mgr.devices


async def test_both_listed_entries_of_one_shelly_become_one(mgr, net, caplog):
    """Both entries were listed by an older version: the one checked successfully last
    stays; the other's password moves to it if it has none, its schedules follow it."""
    second = "0" * 31 + "e"
    _second_entry(net, C, second)
    mgr.devices[C] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 100}
    mgr.devices[second] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 200}
    mgr.credentials.entries[C] = {"gen": 2, "realm": "shelly-c", "ha1": "0" * 64}
    item = mgr.create_schedule(schedule_data(devices=[C, second]), "alice")
    with caplog.at_level(logging.INFO, logger="sfm.manager"):
        await mgr.scan()
    assert second in mgr.devices and C not in mgr.devices
    assert mgr.credentials.entries[second]["realm"] == "shelly-c" and C not in mgr.credentials.entries
    assert item["devices"] == [second]
    assert sum("lists this Shelly twice" in r.getMessage() for r in caplog.records) == 1
    await mgr.scan()  # merged once: no further log line
    assert second in mgr.devices and C not in mgr.devices


async def test_duplicate_entries_keep_their_own_password_and_wait_for_running_work(mgr, net):
    """The kept entry keeps its own password and that of its default configuration (the
    other one's are dropped); a duplicate a check,
    installation or reload runs on stays listed until a later check; entries without a
    MAC address are never merged."""
    second = "0" * 31 + "e"
    _second_entry(net, C, second)
    mgr.devices[C] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 300}
    mgr.devices[second] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 200}
    mgr.credentials.entries[C] = {"gen": 2, "realm": "own", "ha1": "1" * 64}
    mgr.credentials.entries[second] = {"gen": 2, "realm": "other", "ha1": "2" * 64}
    mgr.default_config_passwords.store(C, "Def-own 1")
    mgr.default_config_passwords.store(second, "Def-other 2")
    mgr.reloading.add(second)
    await mgr.scan()
    assert C in mgr.devices and second in mgr.devices and "removed" not in mgr.devices[second]
    mgr.reloading.discard(second)
    await mgr.scan()
    assert second not in mgr.devices and mgr.credentials.entries[C]["realm"] == "own"
    assert second not in mgr.credentials.entries
    assert mgr.default_config_passwords.get(C) == "Def-own 1" and not mgr.default_config_passwords.has(second)
    third = "0" * 31 + "f"
    net.extra_registry.append({"id": third, "name": "No MAC", "identifiers": [["shelly", third]],
                               "configuration_url": "http://192.168.1.12/", "connections": []})
    await mgr.scan()
    assert third in mgr.devices and C in mgr.devices


async def test_merged_shelly_keeps_its_own_entry_and_counts_both_battery_sensors(mgr, net):
    """The kept device keeps the address of its own entry (also if the other one was
    changed later in Home Assistant); a battery sensor on either entry counts for it."""
    await mgr.scan()
    second = "0" * 31 + "e"
    _second_entry(net, C, second, ip="192.168.1.99", modified=9e9)
    await mgr.scan()
    dev = mgr.devices[C]
    assert second not in mgr.devices and dev["origin"] == "http://192.168.1.12"
    assert dev["status"] == manager_core.STATUS_READY and mgr._with_duplicates({second}) == {second, C}
    await mgr.check_device(C, "u")
    assert mgr.devices[C]["status"] == manager_core.STATUS_READY and second not in mgr.devices


async def test_listed_duplicate_is_merged_only_by_a_full_check_while_nothing_waits_on_it(mgr, net, caplog):
    """A listed second entry stays while a password action or a backup run runs or an
    installation is scheduled for it, and a single check of any device never removes it; the next full
    check without both merges it."""
    second = "0" * 31 + "e"
    _second_entry(net, C, second)
    mgr.devices[C] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 300}
    mgr.devices[second] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 200}
    both = (C, second)  # either one may be dropped (the one checked successfully last stays)
    mgr.password_actions.update(dict.fromkeys(both, 1))
    await mgr.scan()
    assert all(i in mgr.devices for i in both)
    mgr.password_actions.clear()
    mgr.backup_job = {"total": 1, "done": 0, "finished": False, "results": []}
    await mgr.scan()
    assert all(i in mgr.devices for i in both)
    mgr.backup_job = None
    await mgr.check_device(A, "u")
    assert all(i in mgr.devices for i in both)
    for i in both:
        mgr.devices[i]["planned"] = {"at": 9e9, "target": "1.5.0"}
    await mgr.scan()  # the plans lapse afterwards here (no file provided), with their notice
    assert all(i in mgr.devices for i in both)
    with caplog.at_level(logging.INFO, logger="sfm.manager"):
        await mgr.scan()
    assert (second in mgr.devices) != (C in mgr.devices)  # one stays: the one checked successfully last
    assert sum("lists this Shelly twice" in r.getMessage() for r in caplog.records) == 1


async def test_remove_from_list_only_for_removed_devices(mgr, net):
    """Remove from list: only a removed device, only with confirmation; its data and
    stored password are gone, the log names it."""
    await mgr.scan()
    with pytest.raises(ValueError):
        mgr.forget_device(C, confirm=True)  # still in Home Assistant
    net.removed.add(C)
    await mgr.scan()
    mgr.credentials.entries[C] = {"gen": 2, "realm": "shelly-c", "ha1": "0" * 64}
    with pytest.raises(ValueError):
        mgr.forget_device(C)
    mgr.forget_device(C, confirm=True, user="u")
    assert C not in mgr.devices and C not in mgr.credentials.entries
    entry = mgr.events.entries[-1]
    assert entry["kind"] == "device" and entry["action"] == "forgotten" and entry["device"] == "Garage"


def test_other_shellys_are_listed_read_only():
    """BLU devices behind a Shelly gateway and Shellys of other integrations (by the
    manufacturer text); channels, child devices, Shellys of the Shelly integration,
    disabled entries and other manufacturers are left out."""
    gw = "g" * 32
    registry = [
        {"id": gw, "name": "Hub", "identifiers": [["shelly", "aabbcc"]], "manufacturer": "Shelly"},
        {"id": "trv", "name": "shellyblutrv-1", "name_by_user": "Bedroom thermostat", "identifiers": [["shelly", "aa:01"]],
         "connections": [["bluetooth", "aa:01"]], "via_device_id": gw, "model": "Shelly BLU TRV", "sw_version": "1.2.3"},
        {"id": "ch", "name": "Hub switch 1", "identifiers": [["shelly", "aabbcc-switch:1"]], "via_device_id": gw},
        {"id": "cd", "name": "Hub switch 2", "identifiers": [["shelly", "aabbcc-switch:2"]], "parent_device_id": gw},
        {"id": "dw", "name": "Door", "connections": [["bluetooth", "aa:02"]], "identifiers": [["bthome", "aa:02"]],
         "manufacturer": "Shelly", "model": "SBDW-002C", "sw_version": "1.0.20"},
        {"id": "z", "name": "Hall motion", "identifiers": [["zha", "00:12"]], "manufacturer": "Shelly",
         "model": "Shelly Motion Zigbee"},
        {"id": "m", "name": "Garage sensor", "identifiers": [["mqtt", "zigbee2mqtt_0x1"]], "manufacturer": "Shelly"},
        {"id": "q", "name": "Desk plug", "identifiers": [["matter", "x"]], "manufacturer": "Shelly Group"},
        {"id": "q2", "name": "Gen4 plug", "identifiers": [["matter", "y"], ["shelly", "y"]], "manufacturer": "Shelly"},
        {"id": "off", "name": "Old", "identifiers": [["zha", "1"]], "manufacturer": "Shelly", "disabled_by": "user"},
        {"id": "hue", "name": "Lamp", "identifiers": [["zha", "2"]], "manufacturer": "Signify"},
    ]
    found = {o["id"]: o for o in manager_checks.other_shellys(registry)}
    assert set(found) == {"trv", "dw", "z", "m", "q"}
    assert found["trv"] == {"id": "trv", "name": "Bedroom thermostat", "kind": "blu_gateway", "model": "Shelly BLU TRV",
                            "firmware": "1.2.3", "gateway": "Hub"}
    assert [found[i]["kind"] for i in ("dw", "z", "m", "q")] == ["bluetooth", "zha", "zigbee2mqtt", "matter"]


def test_other_shellys_leave_out_a_listed_shelly_seen_over_bluetooth():
    """A Bluetooth entry whose MAC is the Wi-Fi MAC + 2 of a listed Shelly (registry
    entry or MAC reported by a device) is that Shelly itself; other BLU devices stay."""
    registry = [
        {"id": "p", "name": "Plus 1PM", "identifiers": [["shelly", "p"]], "connections": [["mac", "a0:dd:6c:29:c3:e0"]]},
        {"id": "dup", "name": "shellyplus1pm-4", "connections": [["bluetooth", "A0:DD:6C:29:C3:E2"]],
         "manufacturer": "Shelly", "model": "SNSW-102P16EU"},
        {"id": "dup2", "name": "shellyplus2pm", "connections": [["bluetooth", "08:3A:F2:00:00:01"]],
         "manufacturer": "Shelly"},
        {"id": "near", "name": "Door", "connections": [["bluetooth", "A0:DD:6C:29:C3:E1"]], "manufacturer": "Shelly"},
        {"id": "wrap", "name": "Edge", "connections": [["bluetooth", "00:00:00:00:00:01"]], "manufacturer": "Shelly"},
    ]
    found = manager_checks.other_shellys(registry, ["083AF1FFFFFF", None, "FFFFFFFFFFFF", "bad"])
    assert [o["id"] for o in found] == ["near"]
    assert {o["id"] for o in manager_checks.other_shellys(registry)} == {"dup2", "near", "wrap"}


async def test_host_name_from_the_device_id_only_when_it_resolves(mgr, net):
    """Host name column (option resolve_host_names on): <device id>.local from the ID the
    device reports, shown only when it resolves; a host name of the registry entry wins;
    requests keep the address of the registry entry."""
    assert make_manager(net, resolve_host_names=True).public_state()["host_names"] is True
    mgr.resolve_host_names = True
    own = f"shelly-{A}.local"
    await mgr.scan()
    assert mgr.devices[A]["host_name"] is None  # does not resolve
    net.resolvable.add(own)
    await mgr.scan()
    assert mgr.devices[A]["host_name"] == own and mgr.devices[A]["origin"] == "http://192.168.1.10"
    net.resolvable.add("kitchen.local")
    net.devices[A] = ("Kitchen", "kitchen.local", "1.4.0", "1.5.0")
    await mgr.check_device(A, user="u")
    assert mgr.devices[A]["host_name"] == "kitchen.local"
    net.resolvable.clear()
    await mgr.check_device(A, user="u")
    assert mgr.devices[A]["host_name"] is None


@pytest.mark.parametrize("shelly_name", ["plus1", "Living Room Light"])
async def test_host_name_ignores_the_shelly_name(mgr, net, monkeypatch, shelly_name):
    """Host name column (option resolve_host_names on): a name set on the Shelly is never
    looked up, neither one that is a valid host label nor one with spaces; only
    <device id>.local is, and requests keep the address of the registry entry."""
    looked_up = []
    read_settings = shelly.read_settings  # the fake of conftest.FakeNet

    async def named_settings(*args, **kwargs):
        # The settings of the fake with the Shelly name of this case
        return {**await read_settings(*args, **kwargs), "shelly_name": shelly_name}

    async def lookup(host):
        # Records every looked-up name; every name resolves
        looked_up.append(host)
        return True

    monkeypatch.setattr(shelly, "read_settings", named_settings)
    monkeypatch.setattr(shelly_net, "host_resolves", lookup)
    await mgr.scan()  # option still off: lists the devices without a lookup
    mgr.resolve_host_names = True
    await mgr.check_device(A, user="u")
    own = f"shelly-{A}.local"
    assert mgr.devices[A]["shelly_name"] == shelly_name
    assert looked_up == [own]
    assert mgr.devices[A]["host_name"] == own and mgr.devices[A]["origin"] == "http://192.168.1.10"


async def test_host_names_off_by_default(mgr, net, monkeypatch):
    """Option resolve_host_names off (default): no lookup at all, no host name kept;
    a stored host name is dropped at the start."""
    looked_up = []

    async def lookup(host):
        looked_up.append(host)
        return True

    monkeypatch.setattr(shelly_net, "host_resolves", lookup)
    assert mgr.public_state()["host_names"] is False
    await mgr.scan()
    assert looked_up == [] and all("host_name" not in d for d in mgr.devices.values())
    mgr.devices[A]["host_name"] = "old.local"
    mgr.save()
    assert "host_name" not in make_manager(net).devices[A]
    assert make_manager(net, resolve_host_names=True).devices[A]["host_name"] == "old.local"


async def test_other_shellys_are_kept_with_the_state(mgr, net):
    """The list of other Shellys comes with every check and is part of the state."""
    net.extra_registry.append({"id": "z", "name": "Hall motion", "identifiers": [["zha", "1"]], "manufacturer": "Shelly"})
    await mgr.scan()
    assert [o["id"] for o in mgr.public_state()["others"]] == ["z"]
    mgr.save()
    assert [o["id"] for o in make_manager(net).others] == ["z"]


async def test_battery_device_hint_of_home_assistant(mgr, net):
    """A Shelly battery sensor in HA marks a device that never answered as battery
    device (asleep, not an error); what the device reports later always wins."""
    net.ha_battery.add(C)
    net.asleep.add(C)
    await mgr.scan()
    dev = mgr.devices[C]
    assert dev["status"] == manager_core.STATUS_ASLEEP and dev["battery_source"] == "home_assistant"
    assert [d for d in mgr.public_state()["devices"] if d["id"] == C][0]["battery_source"] == "home_assistant"
    net.asleep.discard(C)
    await mgr.scan()  # awake: the device reports no sleep period
    assert dev["battery"] is False and dev["battery_source"] == "device"
    net.asleep.add(C)
    await mgr.scan()
    assert dev["battery"] is False and dev["status"] == manager_core.STATUS_ERROR
    net.ha_battery.clear()
    net.battery.add(A)
    await mgr.scan()
    assert mgr.devices[A]["battery"] is True and mgr.devices[A]["battery_source"] == "device"


async def test_hint_of_home_assistant_ends_with_its_sensor(mgr, net):
    """Without the sensor in HA the battery marker of HA ends again."""
    net.ha_battery.add(C)
    net.unreachable.add(C)
    await mgr.scan()
    assert mgr.devices[C]["battery"] is True
    net.ha_battery.clear()
    await mgr.scan()
    assert "battery" not in mgr.devices[C] and "battery_source" not in mgr.devices[C]


async def test_registry_entry_without_usable_address(mgr, net, monkeypatch):
    """No usable address in the registry: address_issue with the reason, section
    Attention; a later usable address clears it. The host name of the entry is kept."""
    resolve = shelly_net.resolve_device_origin

    async def failing(url):
        if "192.168.1.12" in str(url):
            raise shelly_net.AddressError(shelly_net.ADDRESS_UNRESOLVED, "Host name garage.local could not be resolved")
        return await resolve(url)

    monkeypatch.setattr(shelly_net, "resolve_device_origin", failing)
    net.extra_registry.clear()
    await mgr.scan()
    dev = mgr.devices[C]
    assert dev["address_issue"] == {"reason": "unresolved", "message": "Host name garage.local could not be resolved"}
    assert dev["status"] == manager_core.STATUS_ERROR and manager_core.section_of(dev) == manager_core.SECTION_ATTENTION
    assert dev.get("host_name") is None  # the registry entry names an IP address
    monkeypatch.setattr(shelly_net, "resolve_device_origin", resolve)
    await mgr.scan()
    assert "address_issue" not in dev


REAL_RESOLVE = shelly_net.resolve_device_origin  # the real address check (the mgr fixture replaces it)


async def test_registry_address_of_home_assistant_is_refused(mgr, net, monkeypatch):
    """Device addresses: a registry entry pointing into the internal network of Home Assistant
    (172.30.32.0/23) or at an address of the app itself gets address_issue with the reason
    home_assistant and section Attention; the full check, the single check and "Try again"
    send nothing there (no device request, no port test). A device at a usual LAN address is
    checked as before."""
    monkeypatch.setattr(shelly_net, "resolve_device_origin", REAL_RESOLVE)
    monkeypatch.setattr(shelly_net, "own_addresses", lambda: {ipaddress.ip_address("192.168.1.40")})
    net.devices[B] = ("Hall", "172.30.32.1", "1.5.0", "1.5.0")
    net.devices[C] = ("Garage", "192.168.1.40", "1.4.0", "1.5.0")
    opened = []

    async def port_open(ip, port):
        opened.append((ip, port))
        return 0.01

    monkeypatch.setattr(shelly, "port_open", port_open)
    await mgr.scan()
    for device_id, address in ((B, "172.30.32.1"), (C, "192.168.1.40")):
        dev = mgr.devices[device_id]
        assert dev["address_issue"] == {"reason": "home_assistant", "message": shelly_net.home_assistant_text(address)}
        assert "origin" not in dev and dev["status"] == manager_core.STATUS_ERROR
        assert manager_core.section_of(dev) == manager_core.SECTION_ATTENTION
    assert mgr.devices[A]["origin"] == "http://192.168.1.10:80" and "address_issue" not in mgr.devices[A]
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY
    await mgr.check_device(B)
    assert mgr.devices[B]["address_issue"]["reason"] == shelly_net.ADDRESS_HOME_ASSISTANT
    steps = await mgr.probe_device(C)
    assert steps["address"] == {"state": "error", "text": shelly_net.home_assistant_text("192.168.1.40")}
    assert steps["port"]["state"] == "skipped" and opened == []
    assert {shelly_net.origin_ip(origin) for origin in net.asked} == {"192.168.1.10"}
    assert not {"172.30.32.1", "192.168.1.40"} & set(net.http_probes)
    # The Shelly integration reports a LAN address again: checked there, the marker is gone
    net.devices[B] = ("Hall", "192.168.1.11", "1.5.0", "1.5.0")
    await mgr.check_device(B)
    assert mgr.devices[B]["origin"] == "http://192.168.1.11:80" and "address_issue" not in mgr.devices[B]


def test_sections_of_the_device_list():
    """Section of a device: removed and ignored first, then recently updated, updates, attention,
    not checked, asleep and up to date."""
    sec = manager_core.section_of
    assert sec({"status": "ready", "removed": 1, "ignored": True}) == "removed"
    assert sec({"status": "ready", "ignored": True}) == "ignored"
    assert sec({"status": "available"}) == "updates"
    # A confirmed installation (also of a beta version): recently updated; an intermediate
    # version and an unconfirmed installation stay with the updates
    assert sec({"status": "up-to-date", "updated": True}) == "updated"
    assert sec({"status": "up-to-date", "updated": True, "beta": True}) == "updated"
    assert sec({"status": "up-to-date", "updated": True, "step_target": "1.6.0"}) == "updates"
    assert sec({"status": "up-to-date", "updated": True, "step_target": ""}) == "updates"
    assert sec({"status": "unconfirmed", "updated": True}) == "updates"
    assert sec({"status": "error", "file": "x.zip", "install_failed": True}) == "updates"
    assert sec({"status": "error"}) == sec({"status": "unconfirmed"}) == "attention"
    assert sec({"status": "up-to-date", "address_issue": {"reason": "missing"}}) == "attention"
    assert sec({"status": "skipped"}) == sec({"status": "unregistered"}) == sec({}) == "not_checked"
    assert sec({"status": "asleep"}) == "asleep"
    assert sec({"status": "up-to-date"}) == "up_to_date"


async def test_shellys_known_to_home_assistant_but_not_listed(mgr, net):
    """Full check: disabled Shelly main devices, discoveries not set up yet and
    ignored discoveries are named with their reason; flows of other integrations,
    user flows and reauthentications, sub-devices, child devices and other domains are not."""
    net.extra_registry = [
        {"id": "d1", "name": "Garden shed plug", "identifiers": [["shelly", "d1"]], "disabled_by": "user",
         "model": "Plus Plug S", "model_id": "SNPL-00112EU"},
        {"id": "d2", "name": "Channel", "identifiers": [["shelly", "d2"]], "disabled_by": "user", "via_device_id": A},
        {"id": "d3", "name": "Child", "identifiers": [["shelly", "d3"]], "disabled_by": "user", "parent_device_id": A},
    ]
    net.ha_entries = [
        {"domain": "shelly", "title": "shelly1-98F4AB", "source": "ignore"},
        {"domain": "shelly", "title": "Kitchen", "source": "zeroconf"},
    ]
    net.ha_flows = [
        {"handler": "shelly", "context": {"source": "zeroconf", "title_placeholders": {"name": "shellyplus1pm-a8032ab1c2d4"}}},
        {"handler": "shelly", "context": {"source": "reauth", "title_placeholders": {"name": "Kitchen"}}},
        {"handler": "hue", "context": {"source": "zeroconf", "title_placeholders": {"name": "Hue bridge"}}},
    ]
    await mgr.scan()
    listing = mgr.public_state()["listing"]
    assert listing["listed"] == 3
    assert listing["missing"] == [
        {"name": "Garden shed plug", "model": "SNPL-00112EU", "reason": "disabled"},
        {"name": "shellyplus1pm-a8032ab1c2d4", "model": None, "reason": "discovered"},
        {"name": "shelly1-98F4AB", "model": None, "reason": "ignored"},
    ]
    net.setup_error = ShellyError("Unauthorized")  # entries and flows not available: disabled devices only
    await mgr.scan()
    assert [m["reason"] for m in mgr.listing["missing"]] == ["disabled"]
    assert make_manager(net).listing == mgr.listing  # kept with the state


@pytest.mark.parametrize("listed", ["3", [1], None, -1, True, 2.5])
def test_unexpected_listing_count_in_the_state_counts_as_zero(net, listed):
    """A stored count that is not a whole number never stops the start."""
    m = make_manager(net)
    m.listing = {"listed": listed, "missing": []}
    m.save()
    assert make_manager(net).listing == {"listed": 0, "missing": []}




async def test_waiting_for_the_update_server_is_shown(mgr, net, monkeypatch):
    """While a device check waits for the Shelly update server the row shows "server",
    afterwards the check goes on as "checking" and ends without activity."""
    seen = []
    original = shelly_cloud.fetch_offer

    async def fetch_offer(*args, **kwargs):
        seen.append(dict(mgr.activity))
        return await original(*args, **kwargs)

    monkeypatch.setattr(shelly_cloud, "fetch_offer", fetch_offer)
    await mgr.scan()
    assert any("server" in activity.values() for activity in seen)
    assert mgr.activity == {}


# ------------------------------------------------- Another Shelly at the address of a known device


def identity(dev):
    """The identity fields of a device entry a check could change."""
    return {k: dev.get(k) for k in ("mac", "type", "model", "gen", "shelly_id", "version", "file", "sha256", "planned")}


@pytest.mark.parametrize("other", [
    {"mac": "FFFFFFFFFFFF"},              # another MAC address
    {"mac": ""},                          # no MAC address at all: not the known device either
    {"mac": "AABBCC00000A", "gen": 1},    # the known MAC address, but another generation
])
async def test_check_refuses_another_shelly_at_the_address(mgr, net, other):
    """A check whose device answers with another MAC address than the registry entry (or
    another generation than the stored one) ends with the error "Another Shelly answers at
    this address": the stored credentials are never looked up (nothing signed is sent), no
    settings are read, and the entry keeps MAC, type, generation, ID, provided file and plan;
    the error is logged as an error, never as "not reachable" or asleep."""
    await mgr.scan()
    dev = mgr.devices[A]
    at = datetime.fromtimestamp(time.time() + 7200, ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%dT%H:%M")
    mgr.plan_install(A, dev["sha256"], at, "alice")
    dev["battery"] = True  # a battery device: still an error, not asleep
    before = identity(dev)
    net.other_device[A] = other
    net.auth_lookups.clear()
    settings = len(net.settings_calls)
    result = await mgr.check_device(A)
    assert result["status"] == manager_core.STATUS_ERROR and dev["message"] == shelly.ANOTHER_SHELLY
    assert dev["error_level"] == "error" and not dev["unreachable"]
    assert identity(dev) == before and not net.auth_lookups and len(net.settings_calls) == settings
    net.other_device.clear()
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_READY and net.auth_lookups and dev.get("planned")


async def test_another_shelly_is_released_only_by_the_device_itself(mgr, net):
    """Checks: once a check found another Shelly at the address, a later result without an
    answer of the device itself (not reachable) shows its own error but keeps the finding –
    the settings stay refused and nothing goes to the address with credentials – and so does
    another finding (the state from before the first one is kept). Only a check that finds
    the device itself ends it. A state of an earlier version (the error without the marker)
    counts as such a finding."""
    await mgr.scan()
    dev = mgr.devices[A]
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    assert dev["other_shelly"]["before"]["status"] == manager_core.STATUS_READY
    net.other_device.clear()
    net.unreachable.add(A)
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] != shelly.ANOTHER_SHELLY
    assert mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    net.auth_lookups.clear()
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.refresh_settings(A)
    assert not net.auth_lookups
    net.unreachable.discard(A)
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    assert dev["other_shelly"]["before"]["status"] == manager_core.STATUS_READY
    net.other_device.clear()
    await mgr.check_device(A)
    assert "other_shelly" not in dev and mgr.edit_blocker(A) is None and dev["status"] == manager_core.STATUS_READY
    dev.update(status=manager_core.STATUS_ERROR, message=shelly.ANOTHER_SHELLY)  # saved by an earlier version
    assert mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    await mgr.check_device(A)
    assert mgr.edit_blocker(A) is None


async def test_registry_mac_decides_and_without_known_mac_the_answer_is_taken(mgr, net):
    """The MAC address of the registry entry is the known one: a stored MAC address that
    differs from it is corrected by a check whose device reports the registry's. Without any
    known MAC address (neither registry nor stored) the check takes the answer as before."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev["mac"] = "FFFFFFFFFFFF"
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_READY and dev["mac"] == "AABBCC00000A"
    dev.pop("mac")
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    assert await mgr._check_entry(A, "Kitchen", "http://192.168.1.10/", {}, mac=None)
    assert dev["mac"] == "FFFFFFFFFFFF"


async def test_reload_refuses_another_shelly_at_the_address(mgr, net):
    """Reload Device Info at an address where another Shelly answers (another MAC address
    or generation): refused with the error text before any credentials are looked up; the
    entry stays as it is."""
    await mgr.scan()
    dev = mgr.devices[A]
    before = identity(dev)
    for other in ({"mac": "FFFFFFFFFFFF"}, {"mac": "AABBCC00000A", "gen": 1}):
        net.other_device[A] = other
        net.auth_lookups.clear()
        with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
            await mgr.reload_device(A)
        assert identity(dev) == before and not net.auth_lookups and "info_refreshed" not in dev
    net.other_device.clear()
    await mgr.reload_device(A)
    assert "info_refreshed" in dev


async def test_reload_compares_with_the_registry_mac(mgr, net, monkeypatch):
    """Reload Device Info compares with the MAC address of the device registry noted at the
    last check, also when no MAC address is stored: another Shelly is refused and its MAC
    address, type and ID are never taken over. The same device has the MAC address of its
    /shelly answer stored at once, also when a later request of the reload fails."""
    await mgr.scan()
    dev = mgr.devices[A]
    assert dev["ha_mac"] == "AABBCC00000A"
    before = identity(dev)
    dev.pop("mac")
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.reload_device(A)
    assert "mac" not in dev and "info_refreshed" not in dev
    assert identity(dev) == {**before, "mac": None}
    net.other_device.clear()
    original = shelly.device_info

    async def device_info(session, origin, auth_for=None, on_identity=None):
        """The /shelly answer arrives, the request after it fails."""

        def stop(gen, sid, mac):
            on_identity(gen, sid, mac)
            raise ShellyError("Incomplete device information from the Shelly")

        return await original(session, origin, auth_for, stop)

    monkeypatch.setattr(shelly, "device_info", device_info)
    with pytest.raises(ShellyError):
        await mgr.reload_device(A)
    assert dev["mac"] == "AABBCC00000A"


async def test_removed_device_answered_by_another_shelly_is_not_reachable(mgr, net):
    """A removed device whose last address is answered by another Shelly: not counted as
    reachable, its stored credentials are never looked up, nothing is checked."""
    await mgr.scan()
    net.removed.add(A)
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    net.auth_lookups.clear()
    await mgr.check_device(A)
    dev = mgr.devices[A]
    assert dev["removed"] and dev["removed_reachable"] is False and not net.auth_lookups
    assert dev["mac"] == "AABBCC00000A"


@pytest.mark.parametrize("error", [TimeoutError(), OSError(28, "No space left on device")])
async def test_update_server_errors_are_not_device_errors(mgr, net, monkeypatch, error):
    """An error of the Shelly update server or of storing its file (e.g. a full disk) is
    shown as "Shelly update server: …" – never as "not reachable" or, for a battery device,
    asleep – also when the download fails."""
    net.battery.add(A)
    net.offer_error = error
    await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"].startswith("Shelly update server: ")
    assert not dev["unreachable"]
    net.offer_error = None
    net.offer_version = "1.6.0"  # a version not downloaded yet

    async def download_firmware(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(shelly_cloud, "download_firmware", download_firmware)
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"].startswith("Shelly update server: ")
    assert not dev["unreachable"]


def test_registry_names_reach_the_log_without_line_breaks():
    """Names of registry entries reach log lines: line breaks and bidi controls are removed."""
    entry = {"name_by_user": "Kitchen\nFAKE LINE‮"}
    assert manager_checks.Checks._entry_name(entry) == "KitchenFAKE LINE"


# ---------------------------------------------------------------- "Try again" at a new address


async def test_try_again_at_a_new_address_reserves_the_check(mgr, net, monkeypatch):
    """"Try again" finds a device that did not answer at a new address from Home Assistant:
    with reserve its single check is reserved, and that check takes over the new origin.
    No answer at the new address: no check; work on the device refuses the probe; the
    full check running: the check is skipped with the reason; without reserve: no check."""
    net.asleep.add(A)
    await mgr.scan()
    assert mgr.devices[A]["unreachable"] is True and mgr.devices[A]["origin"] == "http://192.168.1.10"
    net.asleep.discard(A)
    net.devices[A] = ("Kitchen", "192.168.1.30", "1.4.0", "1.5.0")  # new address in Home Assistant
    answer = {"ok": False}

    async def port_open(_ip, _port):
        return 0.01

    async def answers(_session, _origin):
        if not answer["ok"]:
            raise TimeoutError()
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_open)
    monkeypatch.setattr(shelly, "answers", answers)
    steps = await mgr.probe_device(A, reserve=True)
    assert steps["address"]["moved"] is True and steps["device"]["state"] == "error"
    assert "check" not in steps and not mgr.device_checks
    answer["ok"] = True
    assert "check" not in await mgr.probe_device(A) and not mgr.device_checks  # without reserve
    mgr.reserve_check("all")  # the full check was started meanwhile
    steps = await mgr.probe_device(A, reserve=True)
    assert steps["check"] == {"state": "skipped", "text": manager_core.BLOCKER_TEXTS[manager_core.BLOCK_SCANNING]}
    mgr.progress = None
    mgr.installing.add(A)  # work on the device: refused before anything is asked
    with pytest.raises(ShellyError):
        await mgr.probe_device(A, reserve=True)
    mgr.installing.discard(A)
    assert mgr.devices[A]["origin"] == "http://192.168.1.10" and not mgr.device_checks
    steps = await mgr.probe_device(A, reserve=True)
    assert steps["check"] == {"state": "ok"} and mgr.device_checks == {A: "queued"}
    assert mgr.device_busy(A) == manager_core.BLOCK_CHECKING
    assert await mgr.check_device(A, user="alice") == {"status": manager_core.STATUS_READY, "error": None}
    dev = mgr.devices[A]
    assert dev["origin"] == "http://192.168.1.30" and "unreachable" not in dev and not mgr.device_checks


async def test_try_again_keeps_https_and_the_pin_at_a_new_address(mgr, net, monkeypatch):
    """"Try again" for a device with a trusted certificate that moved (Home Assistant reports
    http at the new address): port 443 of the new IP is tested over HTTPS with the pin of the
    device, never over http; the reserved check keeps HTTPS, and the pin follows the device."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)
    assert mgr.devices[B]["origin"] == HALL_HTTPS
    net.devices[B] = ("Hall", "192.168.1.31", "1.5.0", "1.5.0")  # new address in Home Assistant
    ports, asked = [], []

    async def port_open(ip, port):
        ports.append((ip, port))
        return 0.01

    async def answers(_session, origin, *pin):
        asked.append((origin, pin))
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_open)
    monkeypatch.setattr(shelly, "answers", answers)
    steps = await mgr.probe_device(B, reserve=True)
    assert steps["address"]["moved"] is True and steps["check"] == {"state": "ok"}
    assert ports == [("192.168.1.31", 443)] and asked == [("https://192.168.1.31:443", (CERT_ONE,))]
    await mgr.check_device(B, user="alice")
    hall = mgr.devices[B]
    assert hall["origin"] == "https://192.168.1.31:443" and hall["status"] == manager_core.STATUS_CURRENT
    assert device_tls.pin_for("https://192.168.1.31:443") and device_tls.pin_for(HALL_HTTPS) is None
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED


async def test_single_check_of_an_unreachable_device_reads_home_assistant_anew(mgr, net, monkeypatch):
    """The single check of a device that did not answer at its last attempt reads Home
    Assistant anew (an address reported since then is used); any other single check may
    reuse its answers."""
    scopes = []
    real = mgr._ha_reads

    def spy(fresh=False):
        scopes.append(fresh)
        return real(fresh)

    monkeypatch.setattr(mgr, "_ha_reads", spy)
    net.asleep.add(A)
    await mgr.scan()
    scopes.clear()
    await mgr.check_device(B)
    await mgr.check_device(A)
    net.asleep.discard(A)
    net.devices[A] = ("Kitchen", "192.168.1.30", "1.4.0", "1.5.0")
    await mgr.check_device(A)
    assert mgr.devices[A]["origin"] == "http://192.168.1.30"
    await mgr.check_device(A)
    assert scopes == [False, True, True, False]


async def test_https_origin_drops_the_marker_https_on(mgr, net):
    """The marker https_on (HTTPS on at a Shelly reached over http) never stays with an https
    origin: a pin taken over from a second registry entry and a pinned device of a loaded state
    at an http address both get the https address and lose the marker."""
    await mgr.scan()
    marker = {"at": 1, "sha256": "ab" * 32}
    pin = {"sha256": "cd" * 32, "since": "2026-01-01"}
    kept = mgr.devices[C]
    kept.update(https_on=dict(marker), last_success=9e9)
    assert kept["origin"].startswith("http://")
    second = "0" * 31 + "e"
    _second_entry(net, C, second)
    mgr.devices[second] = {**kept, "tls": dict(pin), "last_success": 1}
    mgr.devices[second].pop("https_on")
    mgr._shelly_entries(net.registry(), full=True)
    assert second not in mgr.devices and kept["tls"] == pin
    assert kept["origin"].startswith("https://") and "new_ip" in kept and "https_on" not in kept
    loaded = {"name": "Loaded", "origin": "http://192.168.1.40:80", "tls": dict(pin), "https_on": dict(marker)}
    manager_core.ManagerCore._check_certificates(loaded)
    assert loaded["origin"] == "https://192.168.1.40:443" and "https_on" not in loaded
    plain = {"name": "Plain", "origin": "http://192.168.1.41:80", "https_on": dict(marker)}
    manager_core.ManagerCore._check_certificates(plain)
    assert plain["https_on"] == marker  # reached over http: the marker stays
