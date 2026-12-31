"""The rules the device list displays (codes per device in api/state): what may be
installed, edited or started from the row menu now, the shown status and section, and
the steps of the multi-device password action – one rule on the server, the UI only
shows it."""

import asyncio

import manager_core
import pytest
import shelly
import shelly_net
from conftest import A, B
from helpers import store


def csrf_headers(client):
    return {"X-CSRF-Token": client.csrf}


def view(mgr, device_id):
    """The device as api/state delivers it."""
    return next(d for d in mgr.public_state()["devices"] if d["id"] == device_id)


async def test_checked_devices_name_their_status_section_and_blockers(mgr):
    """A: update provided (Ready), B: up to date – nothing blocks A; B has nothing to install."""
    await mgr.scan()
    a, b = view(mgr, A), view(mgr, B)
    assert (a["status_shown"], a["section"], a["has_update"], a["retry"]) == ("ready", "updates", True, False)
    assert a["install_blocker"] is None and a["edit_blocker"] is None and a["menu_blocker"] is None
    assert a["settings_at"] and a["downgrade_blocker"] is None
    assert a["plan_blocker"] is None and b["plan_blocker"] is None and a["probe_blocker"] is None
    assert (b["status_shown"], b["section"], b["has_update"]) == ("up-to-date", "up_to_date", False)
    assert b["install_blocker"] == manager_core.BLOCK_NOT_PROVIDED


@pytest.mark.parametrize(
    ("work", "install", "edit", "menu"),
    [
        ("scanning", "scanning", None, "scanning"),
        ("schedule", "schedule_running", None, None),
        ("installing", "installing", "installing", "installing"),
        ("device_check", "checking", "checking", "checking"),
        ("server", "checking", "checking", "checking"),
        # its turn in the full check has not come yet (the full check itself blocks as "scanning")
        ("waiting", None, None, None),
        ("reloading", "reloading", "reloading", "reloading"),
        ("restoring", "restoring", "restoring", "restoring"),
        ("restarting", "restarting", "restarting", "restarting"),
        ("setting", "setting", "setting", "setting"),
        ("ignored", "ignored", None, None),
        ("download_base", "download_base", None, None),
        ("planned", "planned", None, None),
    ],
)
async def test_work_on_the_device_or_the_app_blocks_with_its_code(mgr, work, install, edit, menu):
    await mgr.scan()
    dev = mgr.devices[A]
    if work == "scanning":
        mgr.progress = {"kind": "all", "total": 0, "done": 0, "errors": 0, "phase": "queued"}
    elif work == "schedule":
        mgr.schedule_running = "Night"
    elif work == "installing":
        mgr.installing.add(A)
    elif work == "device_check":
        mgr.device_checks[A] = "queued"
    elif work in ("server", "waiting"):
        mgr.activity[A] = work
    elif work == "restarting":
        mgr.restarting[A] = asyncio.Event()
    elif work == "setting":
        mgr.setting_actions[A] = 1
    elif work == "reloading":
        mgr.reloading.add(A)
    elif work == "restoring":
        mgr.restoring.add(A)
    elif work == "ignored":
        dev["ignored"] = True
    elif work == "download_base":
        mgr.download_base = None
    elif work == "planned":
        dev["planned"] = {"at": 1, "sha256": dev.get("sha256")}
    a = view(mgr, A)
    assert (a["install_blocker"], a["edit_blocker"], a["menu_blocker"]) == (install, edit, menu)
    if work == "restarting":
        assert a["activity"] == "restarting"
    # "Try again" in the device details: blocked by work on the device itself only
    assert a["probe_blocker"] == (edit if work != "ignored" else None)
    if work != "waiting" and work != "ignored":  # a downgrade is also offered for ignored devices
        assert a["downgrade_blocker"] == (install if work != "device_check" else "checking")


async def test_app_wide_buttons_name_why_they_cannot_start(mgr):
    """Check now, Run now of a schedule and Back up now of the Backups tab: the state names why
    they cannot start now (BLOCK_* code), the manager refuses by the same rule."""
    await mgr.scan()
    s = mgr.public_state()
    assert (s["scan_blocker"], s["run_blocker"], s["backup_blocker"]) == (None, None, None)
    mgr._import_storing = True
    s = mgr.public_state()
    assert s["scan_blocker"] == s["run_blocker"] == manager_core.BLOCK_STORE_IMPORT and s["backup_blocker"] is None
    with pytest.raises(shelly.ShellyError, match="Import in progress"):
        mgr.reserve_check("all")
    mgr._import_storing = False
    mgr.progress = {"kind": "all", "total": 0, "done": 0, "errors": 0, "phase": "queued"}
    s = mgr.public_state()
    assert s["scan_blocker"] == s["run_blocker"] == s["backup_blocker"] == manager_core.BLOCK_SCANNING
    with pytest.raises(shelly.ShellyError, match="Check in progress"):
        mgr.reserve_backup_run("all")
    mgr.progress = None
    mgr.backup_job = {"total": 1, "done": 0, "finished": False, "results": []}
    s = mgr.public_state()
    assert s["backup_blocker"] == s["run_blocker"] == manager_core.BLOCK_BACKUP_RUN and s["scan_blocker"] is None
    mgr.backup_job = None
    mgr.installing.add(A)
    s = mgr.public_state()
    assert s["scan_blocker"] == s["run_blocker"] == manager_core.BLOCK_INSTALLING and s["backup_blocker"] is None
    with pytest.raises(shelly.ShellyError, match="installations running: 1"):
        mgr.reserve_check("all")
    mgr.installing.clear()
    mgr.first_start_open = True
    s = mgr.public_state()
    assert s["scan_blocker"] == s["run_blocker"] == manager_core.BLOCK_FIRST_START


async def test_gen1_device_is_not_installable_while_gen1_updates_are_off(mgr):
    await mgr.scan()
    mgr.devices[A]["gen"] = 1
    mgr.gen1_enabled = False
    assert view(mgr, A)["install_blocker"] == manager_core.BLOCK_GEN1


async def test_never_reached_device_cannot_be_edited(mgr):
    await mgr.scan()
    mgr.devices[A].pop("origin")
    assert view(mgr, A)["edit_blocker"] == manager_core.BLOCK_NOT_CHECKED


async def test_another_shelly_blocks_until_the_device_itself_answers(mgr, net):
    """Another Shelly at the address: api/state keeps edit_blocker other_shelly while later
    checks reach nobody (the row shows not reachable, nothing to install) – the menu stays
    open, so Reload Device Info can look for the device – and drops it once a check finds
    the device itself. The marker itself is not part of api/state."""
    await mgr.scan()
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    assert view(mgr, A)["edit_blocker"] == manager_core.BLOCK_OTHER_SHELLY
    net.other_device.clear()
    net.unreachable.add(A)
    await mgr.check_device(A)
    a = view(mgr, A)
    assert a["edit_blocker"] == manager_core.BLOCK_OTHER_SHELLY and a["menu_blocker"] is None
    assert a["status"] == manager_core.STATUS_ERROR and a["message"] != shelly.ANOTHER_SHELLY
    assert "other_shelly" not in a
    assert a["install_blocker"] == manager_core.BLOCK_NOT_PROVIDED
    net.unreachable.discard(A)
    await mgr.check_device(A)
    a = view(mgr, A)
    assert a["edit_blocker"] is None and a["install_blocker"] is None


REAL_RESOLVE = shelly_net.resolve_device_origin  # the real address check (the mgr fixture replaces it)


async def test_device_at_an_address_of_home_assistant_is_never_reached(mgr, net, monkeypatch):
    """Device addresses: a registry entry in the internal network of Home Assistant gets no
    address: api/state names address_issue (home_assistant), section Attention, nothing to
    install and the blocker not_checked for settings, password, restart and backup; the
    device at a usual LAN address keeps no blocker."""
    monkeypatch.setattr(shelly_net, "resolve_device_origin", REAL_RESOLVE)
    net.devices[B] = ("Hall", "172.30.33.10", "1.5.0", "1.5.0")
    await mgr.scan()
    a, b = view(mgr, A), view(mgr, B)
    assert b["address_issue"]["reason"] == shelly_net.ADDRESS_HOME_ASSISTANT and b["ip"] is None
    assert b["section"] == "attention" and b["has_update"] is False
    assert b["edit_blocker"] == manager_core.BLOCK_NOT_CHECKED and b["install_blocker"] == manager_core.BLOCK_NOT_PROVIDED
    assert a["address_issue"] is None and a["edit_blocker"] is None and a["install_blocker"] is None
    assert {shelly_net.origin_ip(origin) for origin in net.asked} == {"192.168.1.10", "192.168.1.12"}


async def test_install_api_follows_install_blocker(client, mgr):
    """The API refuses what the UI shows as blocked, with the server text of the code."""
    await mgr.scan()
    sha = mgr.devices[A]["sha256"]
    mgr.restarting[A] = asyncio.Event()
    r = await client.post(
        f"/api/devices/{A}/install", json={"sha256": sha, "confirm": True}, headers=csrf_headers(client)
    )
    assert r.status == 409 and await r.text() == manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RESTARTING]
    mgr.restarting.clear()
    mgr.devices[A]["ignored"] = True
    r = await client.post(
        f"/api/devices/{A}/install", json={"sha256": sha, "confirm": True}, headers=csrf_headers(client)
    )
    assert r.status == 409 and await r.text() == "Device is ignored – resume it first"


async def test_a_device_in_the_updates_card_stays_there_while_it_is_checked(mgr):
    """The check resets the markers that put a device into the updates or recently updated card
    (updated, a failed installation …): the device stays there until its check ends."""
    await mgr.scan()
    dev = mgr.devices[B]
    dev["updated"] = True  # B was just updated: kept in "Recently updated"
    assert view(mgr, B)["section"] == "updated" and view(mgr, B)["status_shown"] == "updated"
    mgr.reserve_check("device", B)
    dev.pop("updated")  # what the check does at its start
    assert view(mgr, B)["section"] == "updated"
    mgr._end_device_check(B)
    assert view(mgr, B)["section"] == "up_to_date"


async def test_full_check_keeps_the_updates_card_until_it_ends(mgr):
    await mgr.scan()
    mgr.devices[B]["updated"] = True
    seen = []
    real = mgr._check_entry

    async def spy(*args, **kwargs):
        seen.append(view(mgr, B)["section"])
        return await real(*args, **kwargs)

    mgr._check_entry = spy
    await mgr.scan()
    assert seen and set(seen) == {"updated"} and view(mgr, B)["section"] == "up_to_date"


async def test_downgrade_of_an_updated_device_keeps_the_updates_card(mgr, net, monkeypatch, quick_install):
    """A device kept in the recently updated card after its update stays there while it downgrades."""
    await mgr.scan()
    mgr.devices[B]["updated"] = True
    _name, sha = store(mgr, "Plus1", "1.4.0")
    seen = []

    async def trigger(_session, _gen, origin, _url, _auth=None):
        v = view(mgr, B)
        seen.append((v["section"], v["status_shown"], v["has_update"]))
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.4.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    assert await mgr.install(B, sha, "alice", downgrade=True) is True
    assert seen == [("updated", "downgrading", False)]


async def test_bulk_steps_per_mode(mgr):
    await mgr.scan()
    dev = mgr.devices[A]
    dev["auth_enabled"] = False
    assert view(mgr, A)["bulk_step"] == {
        "store": {"action": None, "blocker": "not_protected"},
        "set": {"action": "enable", "blocker": None},
    }
    dev["auth_enabled"] = True
    assert view(mgr, A)["bulk_step"]["set"] == {"action": None, "blocker": "not_stored"}
    assert view(mgr, A)["bulk_step"]["store"] == {"action": "store", "blocker": None}
    dev["auth_enabled"] = None
    assert view(mgr, A)["bulk_step"]["set"]["blocker"] == "unknown_state"
    mgr.restarting[A] = asyncio.Event()
    assert view(mgr, A)["bulk_step"]["store"]["blocker"] == "restarting"
    assert mgr.bulk_password_step(A, "store") == (None, manager_core.BLOCKER_TEXTS["restarting"])


async def test_password_state_reads_the_protection_live(client, mgr, monkeypatch):
    """The password dialog reads the protection before it opens (CSRF like every POST);
    another Shelly at the address and a device that restarts are refused."""
    await mgr.scan()
    answer = {"id": mgr.devices[A]["shelly_id"], "mac": mgr.devices[A]["mac"]}

    async def status(_session, _origin):
        return shelly.Protection(True, answer["id"], answer["id"], mac=answer["mac"])

    monkeypatch.setattr(shelly, "protection_status", status)
    mgr.devices[A]["auth_enabled"] = None
    url = f"/api/devices/{A}/password/state"
    assert (await client.post(url, json={})).status == 403
    r = await client.post(url, json={}, headers=csrf_headers(client))
    assert r.status == 200
    body = await r.json()
    assert body == {"protected": True, "password_set": False} and mgr.devices[A]["auth_enabled"] is True
    answer["id"] = "shellyplus1-ffffffffffff"
    r = await client.post(url, json={}, headers=csrf_headers(client))
    assert r.status >= 400 and "Another Shelly answers at this address" in await r.text()
    answer["id"] = mgr.devices[A]["shelly_id"]
    answer["mac"] = "FFFFFFFFFFFF"  # another MAC address: another Shelly as well
    r = await client.post(url, json={}, headers=csrf_headers(client))
    assert r.status >= 400 and await r.text() == "Another Shelly answers at this address"
    answer["mac"] = mgr.devices[A]["mac"]
    mgr.restarting[A] = asyncio.Event()
    r = await client.post(url, json={}, headers=csrf_headers(client))
    assert r.status >= 400 and await r.text() == manager_core.BLOCKER_TEXTS["restarting"]


async def test_setting_blocker_per_setting(mgr):
    """One setting on multiple devices: the state names per setting why it cannot be changed –
    work on the device first, then Gen1 (access point, websocket debug log), no such setting,
    Bluetooth automatic, the health of the last check (asleep, unreachable, device_error), an
    unknown value."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev.update(ntp="time.local", eco=False, cloud=True, ble=False, debug_ws=False, ap=False)
    assert view(mgr, A)["setting_blocker"] == dict.fromkeys(("ntp", "eco", "cloud", "ble", "debug_ws", "ap"))
    dev.update(gen=1, ble=shelly.AUTO, eco=shelly.UNSUPPORTED, cloud=None)
    assert view(mgr, A)["setting_blocker"] == {
        "ntp": None, "eco": "unsupported", "cloud": "unknown_value", "ble": "ble_auto", "debug_ws": "gen1", "ap": "gen1",
    }
    dev["ble"] = shelly.UNSUPPORTED
    assert mgr.setting_step(A, "ble") == "unsupported"
    # The health of the last check after the fit of the setting, before an unknown value:
    # asleep, then not reachable, then another error of the device itself (device_failed)
    dev.update(status=manager_core.STATUS_ERROR, unreachable=True)
    assert view(mgr, A)["setting_blocker"] == {
        "ntp": "unreachable", "eco": "unsupported", "cloud": "unreachable", "ble": "unsupported", "debug_ws": "gen1",
        "ap": "gen1",
    }
    dev["status"] = manager_core.STATUS_ASLEEP
    assert mgr.setting_step(A, "ntp") == "asleep" and mgr.setting_step(A, "cloud") == "asleep"
    dev.update(status=manager_core.STATUS_ERROR, unreachable=False)
    assert mgr.setting_step(A, "ntp") is None and view(mgr, A)["health_blocker"] is None  # not of the device
    dev["device_failed"] = True
    assert mgr.setting_step(A, "ntp") == "device_error" and view(mgr, A)["health_blocker"] == "device_error"
    dev["status"] = manager_core.STATUS_CURRENT
    assert mgr.setting_step(A, "cloud") == "unknown_value" and view(mgr, A)["health_blocker"] is None
    mgr.restarting[A] = asyncio.Event()
    assert set(view(mgr, A)["setting_blocker"].values()) == {"restarting"}
    assert view(mgr, B)["setting_blocker"]["ntp"] is None


async def test_removed_device_is_left_out_of_a_setting_for_multiple_devices(mgr, monkeypatch):
    """A device removed from Home Assistant is not possible for any setting and skipped with
    that reason, although it still answers; its own settings dialog stays possible."""
    await mgr.scan()
    mgr.devices[A].update(removed=5, eco=False)
    assert set(view(mgr, A)["setting_blocker"].values()) == {"removed"} and view(mgr, A)["edit_blocker"] is None
    written = []

    async def write(*args):
        written.append(args)

    monkeypatch.setattr(shelly, "write_settings", write)
    [result] = await mgr.set_settings("eco", True, [A], confirm=True, user="u")
    assert (result["result"], result["message"]) == ("skipped", "removed from Home Assistant") and written == []
