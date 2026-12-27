"""Device settings and capabilities, password workflow, no secrets in state/logs.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import asyncio
import json
import re

import aiohttp
import data_paths
import manager
import manager_core
import manager_devices
import pytest
import shelly
import shelly_cloud
from conftest import OPTIONS, A, B, C
from helpers import OtherShelly
from shelly import ShellyError

REAL_DEVICE_INFO = shelly.device_info  # the real one: the net fixture replaces it in every test


async def test_settings_refused_while_device_checked(mgr, net):
    """No settings change on a device while it is being checked."""
    await mgr.scan()
    net.gate = asyncio.Event()
    task = asyncio.create_task(mgr.check_device(B))
    await asyncio.sleep(0.05)
    with pytest.raises(ShellyError):
        mgr._settings_device(B)
    net.gate.set()
    await task
    mgr._settings_device(B)  # allowed again


async def test_stored_address_of_home_assistant_reaches_nothing(net, caplog):
    """Device addresses: a stored origin in the internal network of Home Assistant (state file
    edited by hand or written before the rule) is dropped at the start; reading or changing
    the settings, Reload Device Info, Restart, the Wi-Fi signal and the password dialog are
    refused (not checked yet) before any request – the manager has no session, so a request
    could not even start. A stored LAN origin stays usable."""
    devices = {
        A: {"name": "K", "origin": "http://172.30.32.1:80", "gen": 2},
        B: {"name": "H", "origin": "https://172.30.33.5:443", "gen": 2},
        C: {"name": "G", "origin": "http://192.168.1.12:80", "gen": 2},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices}))
    with caplog.at_level("WARNING", logger="sfm.manager"):
        m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert "origin" not in m.devices[A] and "origin" not in m.devices[B]
    assert m.devices[C]["origin"] == "http://192.168.1.12:80" and m.edit_blocker(C) is None
    assert sum("stored address outside the local network" in r.getMessage() for r in caplog.records) == 2
    for device_id in (A, B):
        assert m.edit_blocker(device_id) == manager_core.BLOCK_NOT_CHECKED
        for action, args in (
            (m.refresh_settings, ()),
            (m.change_settings, ({"eco": True}, "u")),
            (m.reload_device, ()),
            (m.restart_device, ()),
            (m.wifi_signal, ()),
            (m.read_protection, ()),
        ):
            with pytest.raises(ShellyError):
                await action(device_id, *args)
    assert net.asked == [] and net.http_probes == []


async def test_settings_refused_while_full_check_waits_for_the_server(mgr, net, monkeypatch):
    """A full check (no single-device reservation) blocks settings, restart and password of
    a device also while its check waits for the Shelly update server ("server")."""
    await mgr.scan()
    server = asyncio.Event()
    original = shelly_cloud.fetch_offer

    async def fetch_offer(*args, **kwargs):
        await server.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(shelly_cloud, "fetch_offer", fetch_offer)
    task = asyncio.create_task(mgr.scan())
    for _ in range(100):
        if mgr.activity.get(B) == "server":
            break
        await asyncio.sleep(0.01)
    assert mgr.activity.get(B) == "server" and mgr.device_checks == {}
    for action in (
        lambda: mgr.change_settings(B, {"eco": True}, "u"),
        lambda: mgr.restart_device(B),
        lambda: mgr.set_device_password(B, "remove", confirm=True),
    ):
        with pytest.raises(ShellyError, match="being checked"):
            await action()
    server.set()
    await task
    mgr._settings_device(B)  # allowed again


@pytest.mark.parametrize("gen", [1, 2], ids=["gen1-basic", "gen2-digest"])
async def test_nothing_goes_to_another_shelly_found_by_the_last_check(mgr, net, gen):
    """The last check of a device found another Shelly at its address: reading and changing
    the settings, Restart and the Wi-Fi signal are refused with that text (edit_blocker
    other_shelly) before any request – over the real transport nothing reaches the other
    Shelly, which asks for the stored password (Gen1 Basic, Gen2+ Digest in the realm of the
    stored password)."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev["gen"] = gen
    realm = "shelly-A" if gen >= 2 else None
    mgr.credentials.store(A, mgr.credentials.candidate(gen, realm, "secret-pw"))
    net.other_device[A] = {"mac": "FFFFFFFFFFFF", "gen": gen}
    await mgr.check_device(A)
    assert dev["message"] == shelly.ANOTHER_SHELLY and mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    info = {"gen": gen, "id": realm, "mac": "FFFFFFFFFFFF", "type": "SHSW-1", "auth": True}
    async with aiohttp.ClientSession() as session, OtherShelly(info, realm) as other:
        mgr.session = session
        dev["origin"] = other.origin
        for action in (
            lambda: mgr.refresh_settings(A),
            lambda: mgr.change_settings(A, {"eco": True}, "u"),
            lambda: mgr.restart_device(A),
            lambda: mgr.wifi_signal(A),
        ):
            with pytest.raises(ShellyError, match=shelly.ANOTHER_SHELLY):
                await action()
    assert other.requests == []


@pytest.mark.parametrize("gen", [1, 2], ids=["gen1-basic", "gen2-digest"])
async def test_actions_compare_the_device_before_they_sign(mgr, net, monkeypatch, gen):
    """Another Shelly took the address of a device since the last check (no finding yet, so
    no blocker): reading and changing the settings, Restart (also from the device row), the
    Wi-Fi signal, the actions of a schedule and (Gen2+) the connection test each read only
    its /shelly answer over the real transport, once, and are refused with "Another Shelly
    answers at this address" – nothing signed reaches it (Gen1 Basic, Gen2+ Digest in the
    realm of the stored password), the entry keeps its data and no finding is noted (only a
    check notes one). The device itself at an address: the same Restart reads its /shelly
    answer, then sends the signed command as before."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev["gen"] = gen
    realm = "shelly-A" if gen >= 2 else None
    mgr.credentials.store(A, mgr.credentials.candidate(gen, realm, "secret-pw"))
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    # The Gen2+ answer leaves out app, ver and fw_id: without the comparison the device info
    # would sign Shelly.GetDeviceInfo with the stored password
    foreign = {"gen": gen, "id": realm, "mac": "FFFFFFFFFFFF", "type": "SHSW-1", "auth": True, "auth_en": True}
    own = {**foreign, "mac": dev["mac"], "fw": "1.0", "app": "Plus1", "ver": "1.4.0", "fw_id": "b-1"}
    kept = {key: dev.get(key) for key in ("status", "message", "mac", "gen", "version", "shelly_id")}
    actions = [
        lambda: mgr.refresh_settings(A),
        lambda: mgr.change_settings(A, {"eco": True}, "u"),
        lambda: mgr.restart_device(A),
        lambda: mgr.restart_watched(A),
        lambda: mgr.wifi_signal(A),
    ]
    async with aiohttp.ClientSession() as session, OtherShelly(foreign, realm) as other, OtherShelly(own, realm) as own_:
        mgr.session = session
        dev["origin"] = other.origin
        for action in actions:
            with pytest.raises(shelly.OtherDeviceError, match=f"^{shelly.ANOTHER_SHELLY}$"):
                await action()
        assert A not in mgr.restarting
        for action in ("restart", "cloud_on"):
            assert await mgr._act(A, action, "u") == {
                "device": "Kitchen", "result": "refused", "detail": shelly.ANOTHER_SHELLY
            }
        count = len(actions) + 2
        if gen >= 2:
            result = await mgr.run_connection_test(A, "u")
            assert result["ok"] is False and result["error"] == shelly.ANOTHER_SHELLY
            count += 1
        assert other.requests == [("GET", "/shelly", None)] * count and not other.signed
        assert {key: dev.get(key) for key in kept} == kept and "other_shelly" not in dev
        assert mgr.edit_blocker(A) is None
        dev["origin"] = own_.origin
        with pytest.raises(shelly.AuthError):
            await mgr.restart_device(A)
    assert own_.requests[0] == ("GET", "/shelly", None) and len(own_.signed) == 1
    assert own_.signed[0][2].startswith("Basic " if gen == 1 else "Digest ")


async def test_reload_ends_another_shelly_once_the_device_itself_answers(mgr, net):
    """Reload Device Info after a check found another Shelly at the address: it runs (the
    /shelly answer is compared before any credentials). Still another Shelly: refused,
    nothing signed, the finding stays. The device itself: the finding ends and its state
    from before comes back (ready, with its file), settings are possible again. After a
    later check that reached nobody, the reload ends the finding and keeps that error."""
    await mgr.scan()
    dev = mgr.devices[A]
    shown = (dev["status"], dev["message"], dev["file"])
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    net.auth_lookups.clear()
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.reload_device(A)
    assert not net.auth_lookups and mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    assert dev["message"] == shelly.ANOTHER_SHELLY and "info_refreshed" not in dev
    net.other_device.clear()
    await mgr.reload_device(A)
    assert (dev["status"], dev["message"], dev["file"]) == shown and "other_shelly" not in dev
    assert mgr.edit_blocker(A) is None and mgr.install_blocker(A) is None and dev["info_refreshed"]
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    net.other_device.clear()
    net.unreachable.add(A)
    await mgr.check_device(A)
    net.unreachable.discard(A)
    await mgr.reload_device(A)
    assert mgr.edit_blocker(A) is None and dev["status"] == manager_core.STATUS_ERROR
    assert dev["message"] != shelly.ANOTHER_SHELLY


@pytest.mark.parametrize("saved", ["without marker", "empty before"])
async def test_reload_ends_another_shelly_without_a_known_state_from_before(mgr, net, saved):
    """Reload Device Info answered by the device itself also ends a finding whose state from
    before is not known – the error saved by an earlier version without the marker, or a
    marker with an empty "before": the error is taken off, the device shows no check result
    (as one never checked) and the settings are possible again; the next check writes its
    real state."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev.update(status=manager_core.STATUS_ERROR, message=shelly.ANOTHER_SHELLY, error_level="error")
    if saved == "empty before":
        dev["other_shelly"] = {"at": 1, "before": {}}
    assert mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    await mgr.reload_device(A)
    assert "other_shelly" not in dev and mgr.edit_blocker(A) is None
    assert not {"status", "message", "error_level", "unreachable"} & set(dev) and dev["info_refreshed"]
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_READY and mgr.edit_blocker(A) is None


async def test_stored_password_can_be_forgotten_while_another_shelly_answers(mgr, net):
    """The last check found another Shelly at the address: the password dialog offers only
    "forget" (the protection read is refused), and forgetting the stored password stays
    possible – it sends nothing – while every action that reaches the device is refused."""
    await mgr.scan()
    mgr.credentials.store(A, mgr.credentials.candidate(2, "shelly-A", "secret-pw"))
    net.other_device[A] = {"mac": "FFFFFFFFFFFF", "gen": 2}
    await mgr.check_device(A)
    assert mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
    with pytest.raises(ShellyError, match=shelly.ANOTHER_SHELLY):
        await mgr.read_protection(A)
    with pytest.raises(ShellyError, match=shelly.ANOTHER_SHELLY):
        await mgr.set_device_password(A, "remove", confirm=True)
    assert mgr.credentials.has_device_password(A)
    await mgr.set_device_password(A, "forget", confirm=True, user="u")
    assert not mgr.credentials.has_device_password(A)
    assert mgr.events.entries[-1]["action"] == "forgotten"


@pytest.fixture
def device_api(monkeypatch):
    """Fake _rpc/_device_json recording the calls; answers from a dict."""
    calls, answers = [], {}

    async def rpc(_session, _origin, method, params=None, auth=None):
        calls.append((method, params))
        answer = answers.get(method, {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def device_json(_session, _origin, path, auth=None, params=None):
        calls.append((path, params))
        answer = answers.get(path, {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(shelly, "_rpc", rpc)
    monkeypatch.setattr(shelly, "_device_json", device_json)
    return calls, answers


async def test_gen2_capabilities(device_api):
    """AP/BLE switches, active webhooks/schedules; unsupported vs. unknown."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"sys": {"device": {"eco_mode": True}}, "wifi": {"ap": {"enable": True}}, "ble": {"enable": False}}
    answers["Webhook.List"] = {"hooks": [{"enable": False}, {"enable": True, "urls": ["http://x"]}], "rev": 1}
    answers["Schedule.List"] = shelly.UnsupportedError("no handler")
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    assert (got["eco"], got["ap"], got["ble"], got["actions"], got["schedules"]) == (True, True, False, True, "unsupported")
    assert "urls" not in json.dumps(got)
    answers["Shelly.GetConfig"] = {"sys": {}, "wifi": {"ap": {"enable": False}}}
    answers["Schedule.List"] = TimeoutError()
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    assert got["ble"] == "unsupported" and got["eco"] == "unsupported" and got["schedules"] is None
    calls.clear()
    await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert [c[0] for c in calls] == ["Shelly.GetConfig"]  # dialogs: one request


@pytest.mark.parametrize(("ble", "state"), [
    ({"enable": True, "rpc": {"enable": True}, "observer": {"enable": False}}, True),  # below 1.5.0
    ({"enable": False, "rpc": {"enable": True}}, False),  # 1.x (also the Gen2 models that stay on 1.7.x)
    ({"rpc": {"enable": False}}, "auto"),  # 2.0.0 and later: no global switch, rpc.enable is none
    ({"rpc": {"enable": True, "keep_running": False}}, "auto"),
    ({}, "auto"),
    ({"enable": "yes"}, "unsupported"),  # a switch without a usable value
    (None, "unsupported"),  # no Bluetooth component
])
async def test_gen2_bluetooth_by_the_reported_fields(device_api, ble, state):
    """Bluetooth is told apart by the fields the device reports, never by version or
    model: the global switch gives on/off as before, a ble component without it is
    "auto" (firmware 2.0+), no component is unsupported."""
    _calls, answers = device_api
    answers["Shelly.GetConfig"] = {"sys": {}} if ble is None else {"sys": {}, "ble": ble}
    answers["Script.List"] = {"scripts": []}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert got["ble"] == state


async def test_gen1_capabilities(device_api):
    """Gen1: AP read-only, schedules from /settings, actions need urls."""
    _calls, answers = device_api
    answers["/settings"] = {"wifi_ap": {"enabled": False}, "relays": [{"default_state": "off", "schedule": True, "schedule_rules": ["0800-0123456-on"]}]}
    answers["/settings/actions"] = {"actions": {"out_on_url": [{"index": 0, "enabled": True, "urls": []}]}}
    got = await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None, extended=True)
    assert (got["ap"], got["ble"], got["schedules"], got["actions"]) == (False, "unsupported", True, False)


async def test_battery_device_detected_from_the_device(device_api):
    """A battery device is detected only from its own answer: Gen2+ wakeup_period above
    0 in the sys status (extended reads only: Sys.GetStatus, with the cloud on
    Shelly.GetStatus, see test_gen2_sys_and_cloud_status_in_one_request) or in the sys
    config, Gen1 sleep_mode.period above 0; missing or 0 means no battery device. An
    unreadable sys status leaves the flag out (the stored value stays)."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"sys": {"device": {"name": "smoke"}}}
    answers["Sys.GetStatus"] = {"wakeup_period": 86400, "wakeup_reason": {"boot": "deepsleep_wake"}}
    assert (await shelly.read_settings(None, 2, "http://1.2.3.4", "PlusSmoke", None, extended=True))["battery"] is True
    calls.clear()
    assert "battery" not in await shelly.read_settings(None, 2, "http://1.2.3.4", "PlusSmoke", None)
    assert ("Sys.GetStatus", None) not in calls   # no extra request outside checks and reloads
    for status in ({"wakeup_period": 0}, {}, {"wakeup_period": True}):
        answers["Sys.GetStatus"] = status
        assert (await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True))["battery"] is False
    answers["Sys.GetStatus"] = shelly.ShellyError("busy")
    assert "battery" not in await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    answers["Shelly.GetConfig"] = {"sys": {"wakeup_period": 7200}}
    assert (await shelly.read_settings(None, 2, "http://1.2.3.4", "HTG3", None))["battery"] is True
    answers["/settings"] = {"sleep_mode": {"period": 6, "unit": "h"}}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHHT-1", None))["battery"] is True
    answers["/settings"] = {}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None))["battery"] is False


async def test_gen2_sys_and_cloud_status_in_one_request(device_api):
    """Extended read with the cloud on and no wakeup_period in the sys config: battery flag
    and cloud connection come from one Shelly.GetStatus (no Cloud.GetStatus, no
    Sys.GetStatus, also none after a failure); only these two values are kept, never
    sys.available_updates or other status data (the update server decides). Not extended
    or with wakeup_period in the sys config, Cloud.GetStatus alone as before."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"cloud": {"enable": True}, "sys": {}}
    answers["Shelly.GetStatus"] = {
        "sys": {"wakeup_period": 86400, "uptime": 1234, "restart_required": True,
                "available_updates": {"stable": {"version": "9.9.9"}, "beta": {"version": "9.9.10-beta1"}}},
        "cloud": {"connected": True},
        "wifi": {"sta_ip": "192.168.1.10", "status": "got ip", "ssid": "HomeNet", "rssi": -60},
    }
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "PlusSmoke", None, extended=True)
    assert (got["battery"], got["cloud_connected"]) == (True, True)
    assert [c[0] for c in calls] == ["Shelly.GetConfig", "Shelly.GetStatus", "Webhook.List", "Schedule.List"]
    dumped = json.dumps(got)
    for leaked in ("available_updates", "9.9.9", "restart_required", "uptime", "1234", "HomeNet", "192.168.1.10"):
        assert leaked not in dumped
    calls.clear()
    answers["Shelly.GetStatus"] = ShellyError("busy")
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "PlusSmoke", None, extended=True)
    assert "battery" not in got and got["cloud_connected"] is None
    assert [c[0] for c in calls] == ["Shelly.GetConfig", "Shelly.GetStatus", "Webhook.List", "Schedule.List"]
    answers["Shelly.GetStatus"] = shelly.UnsupportedError("no handler")
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    assert "battery" not in got and got["cloud_connected"] is None
    answers["Shelly.GetStatus"] = {"sys": {"wakeup_period": 0}}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    assert (got["battery"], got["cloud_connected"]) == (False, None)
    answers["Shelly.GetStatus"] = {"sys": None, "cloud": {"connected": False}}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None, extended=True)
    assert "battery" not in got and got["cloud_connected"] is False
    answers["Cloud.GetStatus"] = {"connected": True}
    calls.clear()
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert got["cloud_connected"] is True and [c[0] for c in calls] == ["Shelly.GetConfig", "Cloud.GetStatus"]
    answers["Shelly.GetConfig"] = {"cloud": {"enable": True}, "sys": {"wakeup_period": 7200}}
    calls.clear()
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "HTG3", None, extended=True)
    assert (got["battery"], got["cloud_connected"]) == (True, True)
    assert [c[0] for c in calls] == ["Shelly.GetConfig", "Cloud.GetStatus", "Webhook.List", "Schedule.List"]


async def test_gen1_device_id_from_the_settings(device_api):
    """Gen1 reports its device ID (also its mDNS host name) in /settings device.hostname."""
    _calls, answers = device_api
    answers["/settings"] = {"device": {"type": "SHSW-1", "hostname": "shelly1-B929CC"}}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None))["gen1_hostname"] == "shelly1-B929CC"
    answers["/settings"] = {}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None))["gen1_hostname"] is None


async def test_ap_and_ble_writes(device_api):
    """Gen2 AP sends only ap.enable; Gen1 AP and BLE are refused."""
    calls, _answers = device_api
    await shelly.write_settings(None, 2, "http://1.2.3.4", {"ap": False, "ble": True})
    assert calls == [("Wifi.SetConfig", {"config": {"ap": {"enable": False}}}), ("BLE.SetConfig", {"config": {"enable": True}})]
    with pytest.raises(ValueError):
        await shelly.write_settings(None, 1, "http://1.2.3.4", {"ap": True})


async def test_websocket_debug_read_and_write(device_api):
    """Gen2+ reads sys.debug.websocket.enable from Shelly.GetConfig and writes only that
    field via Sys.SetConfig; Gen1 has no websocket debug log (unsupported, write refused)."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"sys": {"debug": {"websocket": {"enable": True}, "mqtt": {"enable": False}}}}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert got["debug_ws"] is True
    answers["Shelly.GetConfig"] = {"sys": {}}
    assert (await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None))["debug_ws"] == "unsupported"
    calls.clear()
    await shelly.write_settings(None, 2, "http://1.2.3.4", {"debug_ws": False})
    assert calls == [("Sys.SetConfig", {"config": {"debug": {"websocket": {"enable": False}}}})]
    answers["/settings"] = {}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None))["debug_ws"] == "unsupported"
    with pytest.raises(ValueError, match="websocket debug"):
        await shelly.write_settings(None, 1, "http://1.2.3.4", {"debug_ws": True})
    with pytest.raises(ValueError, match="websocket debug"):
        shelly.validate_settings({"debug_ws": "on"}, [])


async def test_websocket_debug_change_is_read_back_and_logged(client, mgr, net, monkeypatch):
    """Turning the websocket debug log on: read back like the other settings, logged
    with old -> new, not_applied if the device keeps it off; public state shows it;
    refused for a device without it."""
    await mgr.scan()
    stored = {"debug_ws": False}
    written = []

    async def write(_session, _gen, _origin, changes, _auth=None):
        written.append(changes)
        return False

    async def read(*_args, **_kwargs):
        return {"shelly_name": "p", "ntp": None, "eco": False, "ap": False, "ble": False, "debug_ws": stored["debug_ws"], "outputs": []}

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    mgr.devices[A]["debug_ws"] = False
    settings, _restart, verified, not_applied = await mgr.change_settings(A, {"debug_ws": True}, "u")
    assert written == [{"debug_ws": True}] and verified is True and not_applied == ["Websocket debug log"]
    assert settings["debug_ws"] is False and mgr.events.entries[-1]["ok"] is False
    stored["debug_ws"] = True
    _settings, _restart, _verified, not_applied = await mgr.change_settings(A, {"debug_ws": True}, "u")
    entry = mgr.events.entries[-1]
    assert not_applied == [] and entry["ok"] is True
    assert entry["changes"] == [{"setting": "Websocket debug log", "old": "off", "new": "on"}]
    public = next(d for d in mgr.public_state()["devices"] if d["id"] == A)
    assert public["debug_ws"] is True
    mgr.devices[A]["debug_ws"] = "unsupported"
    with pytest.raises(ValueError, match="websocket debug log"):
        await mgr.change_settings(A, {"debug_ws": False}, "u")


@pytest.mark.parametrize(
    ("fw_type", "mode", "key", "with_switch"),
    [
        ("SHDM-2", "white", "light:0", True),  # Dimmer reports mode "white", has only /settings/light/0
        ("SHDM-1", "white", "light:0", True),
        ("SHBDUO-1", "white", "light:0", False),
        ("SHVIN-1", "white", "light:0", False),
        ("SHRGBW2", "white", "white:0", False),
        ("SHRGBW2", "color", "color:0", False),
        ("SHBLB-1", "color", "color:0", False),
    ],
)
async def test_gen1_light_endpoint_by_type(device_api, fw_type, mode, key, with_switch):
    """Gen1 light outputs: color/white by mode only for RGBW2/Bulbs; Dimmer, Duo and
    Vintage report mode "white" but are read and written via /settings/light/<i>."""
    calls, answers = device_api
    answers["/settings"] = {"mode": mode, "lights": [{"default_state": "switch" if with_switch else "off"}]}
    got = await shelly.read_settings(None, 1, "http://1.2.3.4", fw_type, None)
    (output,) = got["outputs"]
    assert output["key"] == key and ("switch" in output["options"]) is with_switch
    calls.clear()
    await shelly.write_settings(None, 1, "http://1.2.3.4", {"aop": {key: "last"}})
    assert calls == [(f"/settings/{key.replace(':', '/')}", {"default_state": "last"})]


async def test_value_not_applied_is_reported_and_logged(client, mgr, net, monkeypatch):
    """The device accepts a change but reads back another value: not_applied names it,
    the activity log entry is failed; an applied change reports nothing."""
    await mgr.scan()
    stored = {"aop": "switch", "ntp": "time.local"}

    async def write(*_args, **_kwargs):
        return False

    async def read(*_args, **_kwargs):
        outputs = [{"key": "light:0", "name": "light:0", "aop": stored["aop"], "options": ["off", "on", "last", "switch"]}]
        return {"shelly_name": "dimmer", "ntp": stored["ntp"], "eco": False, "ap": False, "ble": "unsupported", "outputs": outputs}

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    mgr.devices[A]["outputs"] = (await read())["outputs"]
    settings, restart, verified, not_applied = await mgr.change_settings(A, {"aop": {"light:0": "last"}}, "u")
    assert (restart, verified, not_applied) == (False, True, ["Power-on action light:0"])
    assert settings["outputs"][0]["aop"] == "switch"
    entry = mgr.events.entries[-1]
    assert entry["kind"] == "setting" and entry["ok"] is False and "Not applied by the Shelly" in entry["error"]
    stored["ntp"] = "pool.ntp.org"
    _settings, _restart, verified, not_applied = await mgr.change_settings(A, {"ntp": "pool.ntp.org"}, "u")
    assert (verified, not_applied) == (True, []) and mgr.events.entries[-1]["ok"] is True
    r = await client.post(f"/api/devices/{A}/settings", json={"aop": {"light:0": "off"}}, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 200 and (await r.json())["not_applied"] == ["Power-on action light:0"]


async def test_gen2_identity_from_shelly_endpoint(device_api):
    """Complete /shelly answer: no second GetDeviceInfo request."""
    calls, answers = device_api
    answers["/shelly"] = {"id": "shellyplus1-a", "mac": "aa", "model": "SNSW", "gen": 2, "fw_id": "b", "ver": "1.4.4", "app": "Plus1", "auth_en": True}
    info = await shelly.device_info(None, "http://1.2.3.4")
    assert [c[0] for c in calls] == ["/shelly"] and info["auth_enabled"] is True and info["type"] == "Plus1"


@pytest.mark.parametrize(
    "answer",
    [
        {"gen": 2, "id": "x", "ver": "1.4.4", "fw_id": "b"},  # Gen2+ without "app"
        {"type": "SHSW-1", "mac": "aa"},  # Gen1 without "fw"
        {"gen": "two"},  # no number
        {"gen": {"x": 1}},  # wrong type
    ],
)
async def test_incomplete_identity_is_a_readable_device_error(device_api, answer):
    """A missing or wrongly typed field becomes a ShellyError with a readable
    message instead of a bare KeyError/ValueError text such as "'fw'"."""
    calls, answers = device_api
    answers["/shelly"] = answer
    answers["/rpc/Shelly.GetDeviceInfo"] = answer
    with pytest.raises(ShellyError, match="device information|Invalid value"):
        await shelly.device_info(None, "http://1.2.3.4")


async def test_gen1_password_errors_never_contain_the_url(monkeypatch):
    """Network errors of /settings/login are re-raised without URL/query."""
    import aiohttp

    async def failing(*_args, **_kwargs):
        raise aiohttp.InvalidURL("http://1.2.3.4/settings/login?password=topsecret")

    monkeypatch.setattr(shelly, "_device_json", failing)
    with pytest.raises(shelly.ShellyError) as err:
        await shelly.set_protection(None, 1, "http://1.2.3.4", None, shelly.DeviceAuth(gen=1, password="topsecret"))
    assert "topsecret" not in str(err.value)


def challenge_realm(box):
    """Realm a fake protected device challenges with: "challenge" if set, else its auth
    domain, else its ID."""
    return box.get("challenge") or box["auth_domain"] or box["device_id"]


def fake_read_refused(box, auth):
    """Error of an authenticated read on a fake device, None if it is accepted. A stored
    HA1 of another realm is refused like DeviceAuth does before anything is sent; every
    other attempt is signed and counted in box["signed"]. Gen1 credentials must match
    box["gen1"] = (user name, password)."""
    if not box["protected"]:
        return None
    if auth is not None and auth.ha1 and auth.realm != challenge_realm(box):
        return shelly.ShellyError("Stored device password belongs to another device ID – enter it again")
    box["signed"] = box.get("signed", 0) + 1
    if auth is not None and auth.gen == 1:
        return None if (auth.user, auth.password) == box.get("gen1") else shelly.AuthError(
            "The Shelly rejected the password")
    if auth is None or auth.ha1 != box["ha1"]:
        return shelly.AuthError("The Shelly rejected the password")
    return None


def fake_set_auth(box, realm, new_auth):
    """Shelly.SetAuth on a fake device: the realm becomes its auth domain. Gen1
    /settings/login: user name and password become box["gen1"] (box["max_user"] cuts the
    name like a firmware that shortens it; the answer then reports the shortened name)."""
    if new_auth:
        assert new_auth.gen == 1 or new_auth.realm == realm  # the HA1 is derived from the realm sent
        box.update(protected=True, ha1=new_auth.ha1, auth_domain=realm)
        if new_auth.gen == 1:
            user = new_auth.user[:box.get("max_user") or None]
            box["gen1"] = (user, new_auth.password)
            if user != new_auth.user:
                raise shelly.ShellyError(f"The Shelly reports the user name “{user}” instead of the one sent")
    else:
        box.update(protected=False, ha1=None, auth_domain=None, gen1=None)


@pytest.fixture
async def device(mgr, net, monkeypatch):
    """Checked Gen2 device A with a fake protection state on the device: device_id is the
    ID its /shelly answer reports, mac its MAC address, auth_domain the realm its password
    is bound to (None while unprotected), gen the generation it reports (None: not
    reported), realms the realms Shelly.SetAuth received."""
    await mgr.scan()
    box = {"protected": False, "ha1": None, "fail_write": None, "apply": True, "writes": 0,
           "device_id": mgr.devices[A]["shelly_id"], "mac": mgr.devices[A]["mac"], "auth_domain": None, "realms": []}

    async def status(_session, _origin):
        domain = box["auth_domain"] if box["protected"] else None
        return shelly.Protection(box["protected"], box["device_id"], domain, gen=box.get("gen"), mac=box["mac"])

    async def protect(_session, gen, _origin, realm, new_auth, auth=None):
        box["writes"] += 1
        box["realms"].append(realm)
        if box["apply"]:
            fake_set_auth(box, realm, new_auth)
        if box["fail_write"]:
            raise box["fail_write"]

    async def read(_session, gen, _origin, _type, auth=None, extended=False):
        if error := fake_read_refused(box, auth):
            raise error
        return {}

    monkeypatch.setattr(shelly, "protection_status", status)
    monkeypatch.setattr(shelly, "set_protection", protect)
    monkeypatch.setattr(shelly, "read_settings", read)
    return box


async def test_enable_protection_verified_and_confirmed(mgr, device):
    """Confirmation and acknowledgment are required; success only after verification."""
    with pytest.raises(ValueError):
        await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=False)
    assert device["writes"] == 0
    result = await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True, user="u")
    assert result == {"protected": True} and mgr.credentials.has_device_password(A)
    assert device["realms"] == [mgr.devices[A]["shelly_id"]] == [mgr.credentials.entries[A]["realm"]]
    assert mgr.events.entries[-1]["action"] == "enabled"


async def test_enable_with_ambiguous_answer(mgr, device):
    """Lost answer but the device is protected with the new password: success."""
    device["fail_write"] = TimeoutError()
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    assert mgr.credentials.has_device_password(A)


async def test_change_failure_keeps_previous_credential(mgr, device):
    """Device did not apply the change: old password kept, error logged."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    old = dict(mgr.credentials.entries[A])
    device["apply"] = False
    with pytest.raises(shelly.ShellyError, match="previous password still works"):
        await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True)
    assert mgr.credentials.entries[A] == old
    assert mgr.events.entries[-1]["severity"] == "error"
    assert mgr.password_actions == {}  # no longer counted as running (see _merge_duplicates)


BLOCKED = "The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again"


def counted_reads(monkeypatch, blocked=False):
    """Count the verification reads of the device fixture; blocked: every read raises the
    sign-in block instead."""
    calls = []
    fake = shelly.read_settings

    async def read(*args, **kwargs):
        calls.append(1)
        if blocked:
            raise shelly.AuthBlockedError(BLOCKED)
        return await fake(*args, **kwargs)

    monkeypatch.setattr(shelly, "read_settings", read)
    return calls


@pytest.mark.parametrize("mode", ["change", "remove"])
async def test_refused_set_auth_is_not_verified(mgr, device, monkeypatch, mode):
    """Gen2+: Shelly.SetAuth refused with the stored current password was not executed –
    no verification reads (each would be one more failed sign-in), a text of its own, the
    stored password stays."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    old = dict(mgr.credentials.entries[A])
    device.update(apply=False, fail_write=shelly.AuthError("The Shelly rejected the password"))
    reads = counted_reads(monkeypatch)
    with pytest.raises(shelly.AuthError, match="^The Shelly rejected the stored current password – nothing was changed$"):
        await mgr.set_device_password(A, mode, "pw-2", confirm=True, acknowledged=True)
    assert reads == [] and device["writes"] == 2 and mgr.credentials.entries[A] == old


async def test_blocked_set_auth_is_not_verified(mgr, device, monkeypatch):
    """Gen2+: Shelly.SetAuth answered with the sign-in block: the block text, no reads."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    old = dict(mgr.credentials.entries[A])
    device.update(apply=False, fail_write=shelly.AuthBlockedError(BLOCKED))
    reads = counted_reads(monkeypatch)
    with pytest.raises(shelly.AuthBlockedError, match="temporarily blocks sign-ins"):
        await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True)
    assert reads == [] and mgr.credentials.entries[A] == old


async def test_blocked_verification_is_not_a_rejected_password(mgr, device, monkeypatch):
    """A sign-in block during the verification says nothing about the password: "store"
    shows the block text; "enable" keeps the stored password and names the block, with no
    second verification read."""
    device["protected"] = True
    reads = counted_reads(monkeypatch, blocked=True)
    with pytest.raises(shelly.AuthBlockedError, match="temporarily blocks sign-ins"):
        await mgr.set_device_password(A, "store", "pw-1", confirm=True)
    assert not mgr.credentials.has_device_password(A) and reads == [1]
    device["protected"] = False
    with pytest.raises(shelly.ShellyError) as err:
        await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    assert str(err.value) == f"The new password could not be confirmed – the previously stored password was kept ({BLOCKED})"
    assert not isinstance(err.value, shelly.AuthError) and not mgr.credentials.has_device_password(A) and reads == [1, 1]


async def test_remove_protection_deletes_only_after_success(mgr, device):
    """Credentials are deleted only when the device reports no protection."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    device["apply"] = False
    with pytest.raises(shelly.ShellyError):
        await mgr.set_device_password(A, "remove", confirm=True)
    assert mgr.credentials.has_device_password(A)
    device["apply"] = True
    assert await mgr.set_device_password(A, "remove", confirm=True) == {"protected": False}
    assert not mgr.credentials.has_device_password(A)


async def test_enable_and_change_without_storing(mgr, device):
    """keep=False: the new password is verified on the device but not stored; a change
    without storing deletes the stored password only after the device confirmed it."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True, keep=False)
    assert device["protected"] and not mgr.credentials.has_device_password(A)
    assert mgr.events.entries[-1]["action"] == "enabled" and mgr.events.entries[-1]["stored"] is False
    await mgr.set_device_password(A, "store", "pw-1", confirm=True)
    old = dict(mgr.credentials.entries[A])
    device["apply"] = False
    with pytest.raises(shelly.ShellyError):
        await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True, keep=False)
    assert mgr.credentials.entries[A] == old   # not confirmed: stored password kept
    device["apply"] = True
    await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True, keep=False)
    assert not mgr.credentials.has_device_password(A)
    for mode in ("store", "remove", "forget"):   # only enable/change can skip storing
        with pytest.raises(ValueError, match="storage choice"):
            await mgr.set_device_password(A, mode, "pw-2", confirm=True, keep=False)
    with pytest.raises(ValueError, match="storage choice"):
        await mgr.set_device_password(A, "enable", "pw-3", confirm=True, acknowledged=True, keep="no")


def password_file_full(mgr, monkeypatch):
    """Let every write of the password file fail as on a full disk (other files are written)."""
    real = data_paths.write_atomic

    def full(path, *args, **kwargs):
        if path == mgr.credentials.path:
            raise OSError(28, "No space left on device")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(data_paths, "write_atomic", full)


@pytest.mark.parametrize("keep", [True, False])
async def test_confirmed_change_applies_until_the_restart_when_not_saved(mgr, device, monkeypatch, keep):
    """Device password: the device confirmed the new password but the password file cannot
    be written – the error says so, and the app uses the new password (keep) or no longer
    the old one (not kept) until the restart, so no request signs with a password the
    device no longer accepts."""
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    password_file_full(mgr, monkeypatch)
    with pytest.raises(ShellyError, match="confirmed the new password.*applies only until the app restarts"):
        await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True, keep=keep)
    if keep:
        assert mgr.credentials.entries[A]["ha1"] == shelly.gen2_ha1(mgr.devices[A]["shelly_id"], "pw-2")
    else:
        assert not mgr.credentials.has_device_password(A)
    assert device["ha1"] == shelly.gen2_ha1(mgr.devices[A]["shelly_id"], "pw-2")


async def test_password_dialog_refuses_first_while_passwords_are_unavailable(mgr, device, monkeypatch):
    """Device password: while the stored passwords cannot be read (file or key of the app),
    every action that stores or needs a stored password is refused with the reason before
    the device is contacted – for one device and for several; enabling without storing and
    forgetting stay possible."""
    import credentials

    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    # As after a start with an unreadable file: nothing available, every change refused
    monkeypatch.setattr(mgr.credentials, "_refusal", credentials.PASSWORDS_UNREADABLE)
    monkeypatch.setattr(mgr.credentials, "entries", {})
    asked = []
    status = shelly.protection_status

    async def counted(*args):
        asked.append(1)
        return await status(*args)

    monkeypatch.setattr(shelly, "protection_status", counted)
    writes = device["writes"]
    for mode, keep in (("store", True), ("enable", True), ("change", True), ("change", False), ("remove", True)):
        with pytest.raises(ShellyError, match="^The file of the device passwords cannot be read"):
            await mgr.set_device_password(A, mode, "pw-2", confirm=True, acknowledged=True, keep=keep)
    for mode in ("store", "set"):
        with pytest.raises(ShellyError, match="^The file of the device passwords cannot be read"):
            await mgr.set_passwords(mode, [A], "pw-2", confirm=True, acknowledged=True)
    assert asked == [] and device["writes"] == writes
    device.update(protected=False, ha1=None)
    await mgr.set_device_password(A, "enable", "pw-3", confirm=True, acknowledged=True, keep=False)
    assert device["protected"] and device["writes"] == writes + 1


async def test_store_requires_protected_device(mgr, device):
    """Storing on an unprotected device proves nothing and is refused."""
    with pytest.raises(shelly.ShellyError, match="not password protected"):
        await mgr.set_device_password(A, "store", "pw", confirm=True)
    device["protected"], device["ha1"] = True, shelly.gen2_ha1(mgr.devices[A]["shelly_id"], "right")
    with pytest.raises(shelly.AuthError):
        await mgr.set_device_password(A, "store", "wrong", confirm=True)
    await mgr.set_device_password(A, "store", "right", confirm=True)
    assert mgr.credentials.has_device_password(A)


def former_id(device_id, name="shellymini1pmg3"):
    """The 2.2.0 form of a device ID: another name before the same MAC suffix."""
    return f"{name}-{device_id.rpartition('-')[2]}"


async def test_store_uses_auth_domain_after_id_change(mgr, device, caplog):
    """A password set under the renamed 2.2.0 ID stays bound to it (auth_domain differs
    from id): "store" tests and stores it against that realm, says so once in the log
    (no ID) and leaves the device untouched."""
    sid = mgr.devices[A]["shelly_id"]
    former = former_id(sid)
    device.update(protected=True, auth_domain=former, ha1=shelly.gen2_ha1(former, "right"))
    with caplog.at_level("INFO", logger="sfm.manager"):
        result = await mgr.set_device_password(A, "store", "right", confirm=True, user="u")
    assert result == {"protected": True, "realm_outdated": True}
    assert mgr.credentials.entries[A]["realm"] == former and device["writes"] == 0
    assert mgr.events.entries[-1]["action"] == "stored" and mgr.devices[A]["shelly_id"] == sid
    lines = [r.getMessage() for r in caplog.records if "former device ID" in r.getMessage()]
    assert lines == [
        "Kitchen: stored password is bound to the former device ID of the Shelly – change it once to fix this"
    ]
    blobs = [json.dumps(mgr.events.entries), json.dumps(mgr.public_state()), caplog.text]
    assert not any(former in b or device["ha1"] in b for b in blobs)


async def test_change_binds_password_to_device_id(mgr, device):
    """Change password (the same one is fine) after a store with the former realm:
    Shelly.SetAuth gets the device ID, the HA1 is derived from it and the stored entry
    moves to it; the stored former HA1 still signs the change."""
    sid = mgr.devices[A]["shelly_id"]
    former = former_id(sid)
    device.update(protected=True, auth_domain=former, ha1=shelly.gen2_ha1(former, "right"))
    await mgr.set_device_password(A, "store", "right", confirm=True)
    result = await mgr.set_device_password(A, "change", "right", confirm=True, acknowledged=True)
    assert result == {"protected": True} and device["realms"] == [sid] and device["auth_domain"] == sid
    assert mgr.credentials.entries[A]["realm"] == sid and device["ha1"] == shelly.gen2_ha1(sid, "right")
    assert await mgr.set_device_password(A, "store", "right", confirm=True) == {"protected": True}


async def test_live_device_id_replaces_an_outdated_one(mgr, device):
    """The device ID of the live /shelly answer is the SetAuth realm: a known ID from
    before the update (here the 2.2.0 one) is replaced, so a change really moves the
    password to the restored ID. An answer without ID keeps the known one."""
    sid = mgr.devices[A]["shelly_id"]
    former = former_id(sid)
    device.update(protected=True, auth_domain=former, ha1=shelly.gen2_ha1(former, "right"))
    await mgr.set_device_password(A, "store", "right", confirm=True)
    mgr.devices[A]["shelly_id"] = former   # known ID from a check under 2.2.0
    await mgr.set_device_password(A, "change", "new-pw", confirm=True, acknowledged=True)
    assert device["realms"] == [sid] and mgr.devices[A]["shelly_id"] == sid
    device["device_id"] = None
    await mgr.set_device_password(A, "store", "new-pw", confirm=True)
    assert mgr.devices[A]["shelly_id"] == sid and mgr.credentials.entries[A]["realm"] == sid


async def test_store_falls_back_to_device_id(mgr, device):
    """An auth domain with the former ID while the device still challenges with its ID:
    "store" tests the password once more under the device ID and stores it there. Only
    the candidate of the challenge realm signs, so a wrong password costs one attempt."""
    sid = mgr.devices[A]["shelly_id"]
    former = former_id(sid)
    device.update(protected=True, auth_domain=former, challenge=sid, ha1=shelly.gen2_ha1(sid, "right"))
    with pytest.raises(shelly.AuthError, match="^The Shelly rejected the password$"):
        await mgr.set_device_password(A, "store", "wrong", confirm=True)
    assert device["signed"] == 1 and not mgr.credentials.has_device_password(A)
    assert await mgr.set_device_password(A, "store", "right", confirm=True) == {"protected": True}
    assert device["signed"] == 2 and mgr.credentials.entries[A]["realm"] == sid
    device.update(challenge=None, ha1=shelly.gen2_ha1(former, "right"))
    with pytest.raises(shelly.AuthError, match="^The Shelly rejected the password$"):
        await mgr.set_device_password(A, "store", "wrong", confirm=True)
    assert device["signed"] == 3 and mgr.credentials.entries[A]["realm"] == sid


async def test_live_id_of_another_device_is_kept_out(mgr, device):
    """Another Shelly at the address (its /shelly answer reports another MAC address) is
    refused before anything is sent: no Shelly.SetAuth, no signed test of the password,
    nothing stored, the known ID, MAC address and generation kept, the refusal logged. A
    live ID with another MAC suffix from the known MAC address still never replaces the
    known ID: Shelly.SetAuth gets the known one."""
    sid, mac = mgr.devices[A]["shelly_id"], mgr.devices[A]["mac"]
    other = "shellyplus1-ffffffffffff"
    device.update(device_id=other, mac="FFFFFFFFFFFF")
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    assert device["writes"] == 0 and not mgr.credentials.has_device_password(A)
    device.update(protected=True, auth_domain=other, ha1=shelly.gen2_ha1(other, "pw-1"), signed=0)
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.set_device_password(A, "store", "pw-1", confirm=True)
    assert device["signed"] == 0 and not mgr.credentials.has_device_password(A)
    assert (mgr.devices[A]["shelly_id"], mgr.devices[A]["mac"], mgr.devices[A]["gen"]) == (sid, mac, 2)
    assert mgr.events.entries[-1]["error"] == "Another Shelly answers at this address"
    device.update(mac=mac, protected=False, auth_domain=None)
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True)
    assert device["realms"] == [sid] and mgr.devices[A]["shelly_id"] == sid
    assert mgr.credentials.entries[A]["realm"] == sid


async def test_password_dialog_refuses_another_generation(mgr, device, monkeypatch):
    """A Gen1 answer with the known MAC address at the address of a Gen2 device is another
    Shelly: the protection read and "store" and "enable" are refused before anything is sent
    (no password test, no Shelly.SetAuth, no signed request or Basic header), nothing is
    stored and the known generation, ID and MAC address stay."""
    dev = mgr.devices[A]
    before = (dev["gen"], dev["shelly_id"], dev["mac"])
    tested = []

    async def auth_works(_dev, auth):
        tested.append(auth)
        return True

    monkeypatch.setattr(mgr, "_auth_works", auth_works)
    device.update(gen=1, device_id=None)
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.read_protection(A)
    device["protected"] = True
    for mode in ("store", "enable"):
        with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
            await mgr.set_device_password(A, mode, "pw-1", confirm=True, acknowledged=True)
    assert not tested and device["writes"] == 0 and device.get("signed", 0) == 0
    assert not mgr.credentials.has_device_password(A)
    assert (dev["gen"], dev["shelly_id"], dev["mac"]) == before


async def test_password_dialog_compares_with_the_registry_mac(mgr, net, device, monkeypatch):
    """The MAC address of the device registry noted by the check decides, not a stored one
    that differs from it: with a wrong stored MAC address (the one of the Shelly that answers)
    the check refuses, and so do the protection read and "store" – the typed password is
    never tested against that Shelly and nothing is stored."""
    dev = mgr.devices[A]
    known = dev["mac"]
    tested = []

    async def auth_works(_dev, auth):
        tested.append(auth)
        return True

    monkeypatch.setattr(mgr, "_auth_works", auth_works)
    dev["mac"] = "FFFFFFFFFFFF"
    net.other_device[A] = {"mac": "FFFFFFFFFFFF"}
    await mgr.check_device(A)
    assert dev["message"] == shelly.ANOTHER_SHELLY and dev["ha_mac"] == known
    device.update(mac="FFFFFFFFFFFF", protected=True)
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.read_protection(A)
    with pytest.raises(shelly.OtherDeviceError, match="^Another Shelly answers at this address$"):
        await mgr.set_device_password(A, "store", "pw-1", confirm=True)
    assert not tested and device.get("signed", 0) == 0 and not mgr.credentials.has_device_password(A)
    assert "ha_mac" not in next(d for d in mgr.public_state()["devices"] if d["id"] == A)


@pytest.mark.parametrize("domain", [
    "shellymini1pmg3-ffffffffffff",     # another MAC suffix: another device
    "shelly mini-{suffix}",            # a character a realm never has
    "a" * 32 + "-{suffix}",            # 65 characters: one over 64 (never shortened to fit)
    "-{suffix}",                       # no name before the suffix
    "{suffix}",                        # no hyphen at all
])
async def test_foreign_auth_domain_is_ignored(mgr, device, domain):
    """Only an auth domain of 1-64 letters, digits or hyphens with the device's MAC
    suffix is tried; any other one leaves the device ID as realm, so the password of a
    device bound to it is rejected and nothing is stored."""
    sid = mgr.devices[A]["shelly_id"]
    domain = domain.format(suffix=sid.rpartition("-")[2])
    device.update(protected=True, auth_domain=domain, ha1=shelly.gen2_ha1(domain, "right"))
    with pytest.raises(shelly.AuthError, match="^The Shelly rejected the password$"):
        await mgr.set_device_password(A, "store", "right", confirm=True)
    assert not mgr.credentials.has_device_password(A)


async def test_secrets_never_in_state_or_logs(mgr, device):
    """Neither password nor HA1 appear in the log, state file or public state."""
    await mgr.set_device_password(A, "enable", "Very-Secret-1", confirm=True, acknowledged=True)
    ha1 = mgr.credentials.entries[A]["ha1"]
    blobs = [json.dumps(mgr.events.entries), data_paths.STATE_FILE.read_text(), json.dumps(mgr.public_state())]
    assert not any("Very-Secret-1" in b or ha1 in b for b in blobs)


async def test_public_state_fields(mgr, net):
    """Schedule replaces the hourly interval; the shared-password flag is gone."""
    await mgr.scan()
    state = mgr.public_state()
    assert "interval" not in state and "shared_password_set" not in state
    assert state["schedule"]["days"] == 7 and state["schedule"]["timezone"] == "Europe/Berlin"
    dev = next(d for d in state["devices"] if d["id"] == C)
    assert dev["ap"] is False and dev["ble"] == "unsupported" and dev["ignored"] is False


@pytest.fixture
async def several(mgr, net, monkeypatch):
    """Checked devices A, B, C, each with its own fake protection state."""
    await mgr.scan()
    boxes = {
        f"http://{d[1]}": {"protected": False, "ha1": None, "fail": None, "auth_domain": None,
                           "device_id": mgr.devices[i]["shelly_id"], "mac": mgr.devices[i]["mac"]}
        for i, d in net.devices.items()
    }
    running = {"now": 0, "max": 0}

    async def status(_session, origin):
        box = boxes[origin]
        domain = box["auth_domain"] if box["protected"] else None
        return shelly.Protection(box["protected"], box["device_id"], domain, mac=box["mac"])

    async def protect(_session, gen, origin, realm, new_auth, auth=None):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await asyncio.sleep(0.02)
        running["now"] -= 1
        box = boxes[origin]
        if box["fail"]:
            raise box["fail"]
        fake_set_auth(box, realm, new_auth)

    async def read(_session, gen, origin, _type, auth=None, extended=False):
        if error := fake_read_refused(boxes[origin], auth):
            raise error
        return {}

    monkeypatch.setattr(shelly, "protection_status", status)
    monkeypatch.setattr(shelly, "set_protection", protect)
    monkeypatch.setattr(shelly, "read_settings", read)
    for dev_id in (A, B, C):
        mgr.devices[dev_id]["auth_enabled"] = False
    return {"boxes": boxes, "running": running, "origin": {i: f"http://{d[1]}" for i, d in net.devices.items()}}


async def test_bulk_set_enables_and_changes_per_device(mgr, several):
    """One password for several devices: unprotected ones get protection, protected ones
    with a stored password get the new one; each device is verified, stored and logged
    on its own; parallel up to max_parallel_installs."""
    await mgr.set_device_password(B, "enable", "old-pw", confirm=True, acknowledged=True)
    assert mgr.bulk_password_step(A, "set") == ("enable", "")
    assert mgr.bulk_password_step(B, "set") == ("change", "")
    results = await mgr.set_passwords("set", [A, B, C], "New-Pw-1", confirm=True, acknowledged=True, user="u")
    assert {r["id"]: (r["result"], r["action"]) for r in results} == {
        A: ("ok", "enable"), B: ("ok", "change"), C: ("ok", "enable"),
    }
    assert all(mgr.credentials.has_device_password(i) for i in (A, B, C))
    assert several["running"]["max"] == mgr.options["max_parallel_installs"] == 2
    actions = [e["action"] for e in mgr.events.entries if e["kind"] == "password"]
    assert sorted(actions[-3:]) == ["changed", "enabled", "enabled"]


async def test_bulk_skips_unfit_devices_and_continues_after_errors(mgr, several):
    """Protected without stored password and unknown state: skipped with a reason; a
    failing device does not stop the others."""
    several["boxes"][several["origin"][B]].update(protected=True, ha1="x")
    mgr.devices[B]["auth_enabled"] = True
    mgr.devices[C]["auth_enabled"] = None
    assert mgr.bulk_password_step(B, "set") == (None, "Store the current password first")
    assert mgr.bulk_password_step(C, "set")[0] is None
    assert mgr.bulk_password_step(A, "store") == (None, "Not password protected")
    several["boxes"][several["origin"][A]]["fail"] = shelly.ShellyError("Device refused")
    results = {r["id"]: r for r in await mgr.set_passwords(
        "set", [A, B, C], "New-Pw-1", confirm=True, acknowledged=True)}
    assert results[A]["result"] == "error" and "refused" in results[A]["message"]
    assert results[B]["result"] == "skipped" and results[C]["result"] == "skipped"
    assert not any(mgr.credentials.has_device_password(i) for i in (A, B, C))


async def test_bulk_store_existing_password(mgr, several):
    """Store: the existing password is verified per device; a wrong one is an error."""
    for dev_id in (A, B):
        mgr.devices[dev_id]["auth_enabled"] = True
        several["boxes"][several["origin"][dev_id]].update(
            protected=True, ha1=shelly.gen2_ha1(mgr.devices[dev_id]["shelly_id"], "shared"))
    several["boxes"][several["origin"][B]]["ha1"] = "other"
    results = {r["id"]: r["result"] for r in await mgr.set_passwords("store", [A, B, C], "shared", confirm=True)}
    assert results == {A: "ok", B: "error", C: "skipped"}
    assert mgr.credentials.has_device_password(A) and not mgr.credentials.has_device_password(B)


async def test_bulk_store_after_id_change(mgr, several):
    """Store on several devices also tests a password bound to the former 2.2.0 ID
    against that realm."""
    mgr.devices[A]["auth_enabled"] = True
    former = former_id(mgr.devices[A]["shelly_id"])
    several["boxes"][several["origin"][A]].update(
        protected=True, auth_domain=former, ha1=shelly.gen2_ha1(former, "shared"))
    results = await mgr.set_passwords("store", [A], "shared", confirm=True)
    assert [r["result"] for r in results] == ["ok"] and mgr.credentials.entries[A]["realm"] == former


async def test_bulk_validation(mgr, several):
    """Mode, confirmations, password, selection and storage choice are checked."""
    good = {"confirm": True, "acknowledged": True}
    for args, kwargs, match in (
        (("remove", [A], "pw"), good, "Unknown password action"),
        (("set", [A], "pw"), {"confirm": True}, "stored securely"),
        (("set", [A], "pw"), {"acknowledged": True}, "Confirmation"),
        (("set", [A], ""), good, "No password"),
        (("set", [], "pw"), good, "at least one"),
        (("set", [A, "x"], "pw"), good, "Unknown device"),
        (("store", [A], "pw"), {"confirm": True, "keep": False}, "storage choice"),
    ):
        with pytest.raises(ValueError, match=match):
            await mgr.set_passwords(*args, **kwargs)
    results = await mgr.set_passwords("set", [A, A], "pw", keep=False, **good)
    assert len(results) == 1 and results[0]["result"] == "ok" and not mgr.credentials.has_device_password(A)


async def test_gen1_password_longer_than_50_characters_is_refused(mgr, several, monkeypatch):
    """A Gen1 Shelly accepts at most 50 characters: the server refuses a longer password before
    the device is contacted, for one device and for several (as the dialogs check it)."""
    mgr.devices[A]["gen"] = 1
    asked = []

    async def status(_session, origin):
        asked.append(origin)
        return shelly.Protection(False, None, None)

    monkeypatch.setattr(shelly, "protection_status", status)
    long = "x" * 51
    with pytest.raises(ValueError, match="1–50 characters"):
        await mgr.set_device_password(A, "enable", long, confirm=True, acknowledged=True)
    with pytest.raises(ValueError, match="Gen1 devices accept 1–50 characters"):
        await mgr.set_passwords("set", [A, B], long, confirm=True, acknowledged=True)
    assert not asked  # refused before the device is contacted
    assert not any(mgr.credentials.has_device_password(i) for i in (A, B))
    assert not [e for e in mgr.events.entries if e["kind"] == "password"]


def gen1_device(mgr, several, dev_id, user=None, password=None):
    """Make a device of `several` a Gen1 Shelly, protected with user name and password
    when password is given."""
    mgr.devices[dev_id]["gen"] = 1
    if password is not None:
        several["boxes"][several["origin"][dev_id]].update(protected=True, gen1=(user or "admin", password))
        mgr.devices[dev_id]["auth_enabled"] = True
    return several["boxes"][several["origin"][dev_id]]


async def test_gen1_enable_with_a_user_name(mgr, several):
    """Enable on Gen1 sets, verifies and stores the entered user name; without one the
    device gets "admin" and the entry stays without "user"."""
    gen1_device(mgr, several, A)
    gen1_device(mgr, several, C)
    await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True, username="ops-1")
    await mgr.set_device_password(C, "enable", "pw-2", confirm=True, acknowledged=True)
    assert several["boxes"][several["origin"][A]]["gen1"] == ("ops-1", "pw-1")
    assert mgr.credentials.entries[A] == {"gen": 1, "password": "pw-1", "user": "ops-1"}
    assert several["boxes"][several["origin"][C]]["gen1"] == ("admin", "pw-2")
    assert mgr.credentials.entries[C] == {"gen": 1, "password": "pw-2"}
    assert (await mgr.read_protection(A))["username"] == "ops-1"
    assert (await mgr.read_protection(C))["username"] == "admin"
    assert "username" not in await mgr.read_protection(B)  # Gen2+: always admin


async def test_gen1_store_with_a_user_name(mgr, several):
    """Store tests the entered user name with the password: the wrong name is refused and
    nothing is stored, the right one is stored and used for later sign-ins."""
    gen1_device(mgr, several, A, "ops-1", "pw-1")
    with pytest.raises(shelly.AuthError, match=f"^{manager_devices.GEN1_LOGIN_REJECTED}$"):  # names both
        await mgr.set_device_password(A, "store", "pw-1", confirm=True)
    assert not mgr.credentials.has_device_password(A)
    await mgr.set_device_password(A, "store", "pw-1", confirm=True, username="ops-1")
    assert mgr.credentials.auth_for(A, 1).user == "ops-1"


async def test_gen1_change_keeps_the_stored_user_name(mgr, several):
    """Change sends and stores the user name of the stored password, also when another
    name is passed; remove works with it as well."""
    box = gen1_device(mgr, several, A, "ops-1", "pw-1")
    await mgr.set_device_password(A, "store", "pw-1", confirm=True, username="ops-1")
    await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True, username="other")
    assert box["gen1"] == ("ops-1", "pw-2") and mgr.credentials.entries[A]["user"] == "ops-1"
    await mgr.set_device_password(A, "remove", confirm=True)
    assert box["protected"] is False and not mgr.credentials.has_device_password(A)


async def test_gen1_entry_without_user_name_signs_in_as_admin(mgr, several):
    """An entry of an older version (no "user") signs in as "admin" and keeps it on change."""
    box = gen1_device(mgr, several, A, "admin", "pw-1")
    mgr.credentials.entries[A] = {"gen": 1, "password": "pw-1"}
    await mgr.set_device_password(A, "change", "pw-2", confirm=True, acknowledged=True)
    assert box["gen1"] == ("admin", "pw-2") and mgr.credentials.entries[A] == {"gen": 1, "password": "pw-2"}


async def test_gen1_user_name_reported_differently_is_not_stored(mgr, several):
    """A device that reports another user name after enable is not confirmed: the error
    names the reported name and nothing is stored."""
    box = gen1_device(mgr, several, A)
    box["max_user"] = 3
    with pytest.raises(ShellyError, match="could not be confirmed.*“ops”"):
        await mgr.set_device_password(A, "enable", "pw-1", confirm=True, acknowledged=True, username="ops-1")
    assert not mgr.credentials.has_device_password(A)


async def test_user_name_validation(mgr, several, monkeypatch):
    """An invalid user name and any other name than "admin" for Gen2+ are refused before
    the device is contacted, for one device and for several."""
    asked = []

    async def status(_session, origin):
        asked.append(origin)
        return shelly.Protection(False, None, None)

    monkeypatch.setattr(shelly, "protection_status", status)
    gen1_device(mgr, several, A)
    for name in ("a:b", "a b", "Bürger", "x" * 51, ""):
        with pytest.raises(ValueError, match="user name must have"):
            await mgr.set_device_password(A, "enable", "pw", confirm=True, acknowledged=True, username=name)
        with pytest.raises(ValueError, match="user name must have"):
            await mgr.set_passwords("set", [A, B], "pw", confirm=True, acknowledged=True, username=name)
    with pytest.raises(ValueError, match="always use the user name"):
        await mgr.set_device_password(B, "enable", "pw", confirm=True, acknowledged=True, username="ops")
    assert not asked and not [e for e in mgr.events.entries if e["kind"] == "password"]


async def test_bulk_user_name_only_for_gen1(mgr, several):
    """Several devices: the user name goes to the Gen1 devices that get protection, a
    Gen1 device whose password is changed keeps its stored name, Gen2+ devices use admin."""
    gen1_device(mgr, several, A)
    box_c = gen1_device(mgr, several, C, "keep-me", "old-pw")
    await mgr.set_device_password(C, "store", "old-pw", confirm=True, username="keep-me")
    results = await mgr.set_passwords("set", [A, B, C], "New-Pw-1", confirm=True, acknowledged=True,
                                      username="ops-1")
    assert {r["id"]: (r["result"], r["action"]) for r in results} == {
        A: ("ok", "enable"), B: ("ok", "enable"), C: ("ok", "change"),
    }
    assert mgr.credentials.entries[A]["user"] == "ops-1" and box_c["gen1"] == ("keep-me", "New-Pw-1")
    assert mgr.credentials.entries[C]["user"] == "keep-me" and "user" not in mgr.credentials.entries[B]


async def test_gen2_password_up_to_128_characters(mgr, several):
    """Gen2+ takes up to 128 characters for several devices."""
    results = await mgr.set_passwords("set", [B], "x" * 51, confirm=True, acknowledged=True)
    assert results[0]["result"] == "ok"


async def test_gen2_cloud_and_bluetooth_proxy(device_api):
    """Cloud switch (Shelly.GetConfig) and its connection (Cloud.GetStatus, only while
    on; extended reads may take it from Shelly.GetStatus, see
    test_gen2_sys_and_cloud_status_in_one_request); Home Assistant's Bluetooth proxy
    script (Script.List, only while Bluetooth is on: running script with exactly that
    name)."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"cloud": {"enable": True}, "ble": {"enable": True}}
    answers["Cloud.GetStatus"] = {"connected": False}
    answers["Script.List"] = {"scripts": [{"id": 1, "name": "aioshelly_ble_integration", "enable": True, "running": True}]}
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1")
    assert (result["cloud"], result["cloud_connected"], result["ble_proxy"]) == (True, False, True)
    answers["Script.List"] = {"scripts": [{"id": 1, "name": "aioshelly_ble_integration", "running": False}]}
    assert (await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1"))["ble_proxy"] is False
    calls.clear()
    answers["Shelly.GetConfig"] = {"cloud": {"enable": False}, "ble": {"enable": False}}
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1")
    assert (result["cloud"], result["cloud_connected"], result["ble_proxy"]) == (False, None, False)
    assert [c[0] for c in calls] == ["Shelly.GetConfig"]  # no further request while both are off
    answers["Shelly.GetConfig"] = {}
    assert (await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1"))["cloud"] == shelly.UNSUPPORTED
    assert [c[0] for c in calls][-1] == "Shelly.GetConfig"  # no Bluetooth: no Script.List
    # Firmware 2.0+ (Bluetooth switched by the Shelly itself): the proxy script is read as well
    answers["Shelly.GetConfig"] = {"cloud": {"enable": False}, "ble": {"rpc": {"enable": False}}}
    answers["Script.List"] = {"scripts": [{"id": 1, "name": "aioshelly_ble_integration", "running": True}]}
    calls.clear()
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1")
    assert (result["ble"], result["ble_proxy"]) == (shelly.AUTO, True)
    assert [c[0] for c in calls] == ["Shelly.GetConfig", "Script.List"]


async def test_gen2_bluetooth_auto_activity_from_the_status(device_api):
    """Bluetooth switched by the Shelly itself (firmware 2.0+): whether it is in use comes
    from the "flags" of the ble status in Shelly.GetStatus, which then replaces Sys.GetStatus
    or Cloud.GetStatus (no extra request); without a status read it is left out (stored value
    kept); a switch below 2.0 clears it."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"cloud": {"enable": False}, "ble": {"rpc": {"enable": True}}}
    answers["Shelly.GetStatus"] = {"sys": {"wakeup_period": 0}, "ble": {"addr": "aa", "flags": ["advertising"]}}
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1", extended=True)
    assert result["ble_active"] is True and result["battery"] is False and result["cloud_connected"] is None
    assert "Sys.GetStatus" not in [c[0] for c in calls] and "Cloud.GetStatus" not in [c[0] for c in calls]
    # Idle: no flags list; unknown flags count as idle
    for ble in ({"addr": "aa"}, {"addr": "aa", "flags": ["pairing", 3]}):
        answers["Shelly.GetStatus"] = {"sys": {}, "ble": ble}
        assert (await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1", extended=True))["ble_active"] is False
    # While the cloud is on, a plain read takes it with the cloud connection (one request)
    answers["Shelly.GetConfig"] = {"cloud": {"enable": True}, "ble": {}}
    answers["Shelly.GetStatus"] = {"cloud": {"connected": True}, "ble": {"flags": ["scanning"]}}
    calls.clear()
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1")
    assert (result["ble_active"], result["cloud_connected"]) == (True, True) and "battery" not in result
    assert [c[0] for c in calls] == ["Shelly.GetConfig", "Shelly.GetStatus", "Script.List"]
    # Cloud off and a plain read: no status request, the stored value stays
    answers["Shelly.GetConfig"] = {"cloud": {"enable": False}, "ble": {}}
    calls.clear()
    result = await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1")
    assert "ble_active" not in result and [c[0] for c in calls] == ["Shelly.GetConfig", "Script.List"]
    # Failed status read: left out; a Bluetooth switch (below 2.0) clears it
    answers["Shelly.GetStatus"] = shelly.ShellyError("boom")
    assert "ble_active" not in await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1", extended=True)
    answers["Shelly.GetConfig"] = {"ble": {"enable": True}}
    assert (await shelly.read_settings(None, 2, "http://192.168.1.10", "Plus1"))["ble_active"] is None


async def test_gen1_cloud_from_the_settings(device_api):
    """Gen1: cloud and its connection come with /settings; the switch is
    /settings/cloud?enabled=1|0."""
    calls, answers = device_api
    answers["/settings"] = {"cloud": {"enabled": True, "connected": True}}
    result = await shelly.read_settings(None, 1, "http://192.168.1.10", "SHSW-1")
    assert (result["cloud"], result["cloud_connected"], result["ble_proxy"]) == (True, True, False)
    await shelly.write_settings(None, 1, "http://192.168.1.10", {"cloud": False})
    assert ("/settings/cloud", {"enabled": "0"}) in calls


async def test_gen2_cloud_switch_changes_only_enable(device_api):
    """Cloud.SetConfig with config.enable only; a restart request of the device is passed on."""
    calls, answers = device_api
    answers["Cloud.SetConfig"] = {"restart_required": True}
    assert await shelly.write_settings(None, 2, "http://192.168.1.10", {"cloud": True}) is True
    assert calls == [("Cloud.SetConfig", {"config": {"enable": True}})]
    with pytest.raises(ValueError):
        shelly.validate_settings({"cloud": "on"}, [])


async def test_cloud_change_is_logged_and_read_back(mgr, net, monkeypatch):
    """The cloud switch goes through change_settings: refused if the device has none,
    logged with old and new value."""
    await mgr.scan()
    writes = []

    async def write(_session, _gen, _origin, changes, _auth=None):
        writes.append(changes)
        return False

    monkeypatch.setattr(shelly, "write_settings", write)
    mgr.devices[A]["cloud"] = shelly.UNSUPPORTED
    with pytest.raises(ValueError):
        await mgr.change_settings(A, {"cloud": False})
    mgr.devices[A]["ble"] = shelly.AUTO  # firmware 2.0+: no Bluetooth switch to write
    with pytest.raises(ValueError, match="global Bluetooth switch"):
        await mgr.change_settings(A, {"ble": False})
    assert writes == []
    mgr.devices[A]["cloud"] = True
    await mgr.change_settings(A, {"cloud": False}, user="u")
    assert writes == [{"cloud": False}]
    entry = mgr.events.list()[0]
    assert entry["kind"] == "setting" and {"setting": "Cloud", "old": "on", "new": "off"} in entry["changes"]


async def test_wifi_signal_only_for_a_device_on_wifi(device_api):
    """Wi-Fi signal: Gen2+ Wifi.GetStatus with status "got ip", Gen1 /status wifi_sta;
    a device on the cable (no Wi-Fi connection) has none; connected without a usable
    value is an error (the dialog shows "unknown")."""
    _calls, answers = device_api
    answers["Wifi.GetStatus"] = {"status": "got ip", "rssi": -83}
    assert await shelly.wifi_signal(None, 2, "http://192.168.1.10") == -83
    answers["Wifi.GetStatus"] = {"status": "disconnected", "rssi": 0}
    assert await shelly.wifi_signal(None, 2, "http://192.168.1.10") is None
    answers["Wifi.GetStatus"] = shelly.UnsupportedError("no Wi-Fi")
    assert await shelly.wifi_signal(None, 2, "http://192.168.1.10") is None
    answers["/status"] = {"wifi_sta": {"connected": True, "rssi": -58}}
    assert await shelly.wifi_signal(None, 1, "http://192.168.1.10") == -58
    answers["/status"] = {"wifi_sta": {"connected": True, "rssi": "strong"}}
    with pytest.raises(ShellyError):
        await shelly.wifi_signal(None, 1, "http://192.168.1.10")
    answers["Wifi.GetStatus"] = {"status": "got ip"}
    with pytest.raises(ShellyError):
        await shelly.wifi_signal(None, 2, "http://192.168.1.10")


async def test_access_point_form_read_and_write(device_api):
    """Gen2+ reads the access point details (network name, open, range extender – never a
    password, the device does not return one) and writes the form in one Wifi.SetConfig:
    a password protects it, open sends no password; turning it off sends only enable."""
    calls, answers = device_api
    answers["Shelly.GetConfig"] = {"wifi": {"ap": {"enable": False, "ssid": "ShellyPlus1-A8", "is_open": True,
                                                   "range_extender": {"enable": False}}}}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert got["ap_config"] == {"ssid": "ShellyPlus1-A8", "open": True, "range_extender": False}
    answers["Shelly.GetConfig"] = {"wifi": {"ap": {"enable": True}}}
    got = await shelly.read_settings(None, 2, "http://1.2.3.4", "Plus1", None)
    assert got["ap_config"] == {"ssid": None, "open": None, "range_extender": None}
    answers["/settings"] = {}
    assert (await shelly.read_settings(None, 1, "http://1.2.3.4", "SHSW-1", None))["ap_config"] is None

    calls.clear()
    form = {"enable": True, "ssid": " Garden ", "security": "password", "password": "secret 1", "range_extender": True}
    await shelly.write_settings(None, 2, "http://1.2.3.4", shelly.validate_settings({"ap_config": form}, []))
    assert calls == [("Wifi.SetConfig", {"config": {"ap": {"enable": True, "ssid": "Garden", "pass": "secret 1",
                                                           "is_open": False, "range_extender": {"enable": True}}}})]
    calls.clear()
    form = {"enable": True, "ssid": "", "security": "open", "accept_open": True}
    await shelly.write_settings(None, 2, "http://1.2.3.4", shelly.validate_settings({"ap_config": form}, []))
    assert calls == [("Wifi.SetConfig", {"config": {"ap": {"enable": True, "ssid": None, "pass": None, "is_open": True}}})]
    calls.clear()
    form = {"enable": False, "ssid": "x", "security": "open"}
    await shelly.write_settings(None, 2, "http://1.2.3.4", shelly.validate_settings({"ap_config": form}, []))
    assert calls == [("Wifi.SetConfig", {"config": {"ap": {"enable": False}}})]
    calls.clear()
    keep = shelly.validate_settings({"ap_config": {"enable": True, "security": "keep"}}, [])
    await shelly.write_settings(None, 2, "http://1.2.3.4", keep)
    assert calls == [("Wifi.SetConfig", {"config": {"ap": {"enable": True}}})]
    with pytest.raises(ValueError):
        await shelly.write_settings(None, 1, "http://1.2.3.4", keep)


@pytest.mark.parametrize(
    "form",
    [
        None,
        {"enable": "yes"},
        {"enable": True},  # no security
        {"enable": True, "security": "password"},  # no password
        {"enable": True, "security": "password", "password": ""},
        {"enable": True, "security": "password", "password": "x" * 64},  # the Shelly takes 8 to 63
        {"enable": True, "security": "password", "password": "x" * 7},
        {"enable": True, "security": "password", "password": "secret\n12"},
        {"enable": True, "security": "open"},  # open not confirmed
        {"enable": True, "security": "keep", "ssid": "x" * 30},
        {"enable": True, "security": "keep", "ssid": "a\nb"},
        {"enable": True, "security": "keep", "range_extender": "on"},
    ],
)
def test_access_point_form_is_checked(form):
    with pytest.raises(ValueError):
        shelly.validate_settings({"ap_config": form}, [])


@pytest.mark.parametrize("password", ["x" * 8, "x" * 63, "with space", "!~#{}<>|\\'\""])
def test_access_point_password_lengths_the_shelly_takes(password):
    """8 to 63 printable ASCII characters pass (the Shelly refuses other lengths with -113)."""
    form = {"enable": True, "security": "password", "password": password}
    assert shelly.validate_settings({"ap_config": form}, [])["ap_config"]["password"] == password


@pytest.mark.parametrize(("password", "shown"), [("pässwörd", "ä"), ("password€", "€"), ("tab\tpassword", "?"),
                                                 ("x" * 7 + "é", "é")])
def test_access_point_password_ascii_only(password, shown):
    """WPA2: printable ASCII only – the error names the first character the Shelly cannot use."""
    form = {"enable": True, "security": "password", "password": password}
    with pytest.raises(ValueError, match=f"cannot use: {re.escape(shown)}$"):
        shelly.validate_settings({"ap_config": form}, [])


async def test_access_point_form_logs_no_password(mgr, net, monkeypatch, caplog):
    """The access point password goes to the device only: not in the log entry, the app
    log, the answer or the stored state; the entry names the changes."""
    await mgr.scan()
    written = []

    async def write(_session, _gen, _origin, changes, _auth=None):
        written.append(changes)
        return False

    async def read(*_args, **_kwargs):
        return {"ap": True, "ap_config": {"ssid": "Garden", "open": False, "range_extender": None}, "outputs": []}

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    mgr.devices[A].update(ap=False, ap_config={"ssid": None, "open": True, "range_extender": None})
    form = {"enable": True, "ssid": "Garden", "security": "password", "password": "hunter2-secret"}
    caplog.set_level("DEBUG")
    settings, _restart, verified, not_applied = await mgr.change_settings(A, {"ap_config": form}, "u")
    assert written[0]["ap_config"]["password"] == "hunter2-secret" and verified and not_applied == []
    entry = mgr.events.entries[-1]
    assert entry["changes"] == [{"setting": "Access point", "old": "off", "new": "on"},
                                {"setting": "Access point name", "old": "default", "new": "Garden"},
                                {"setting": "Access point security", "old": "open", "new": "new password"}]
    mgr.save()
    for text in (json.dumps(mgr.events.entries), caplog.text, json.dumps(settings), json.dumps(mgr.devices),
                 data_paths.STATE_FILE.read_text()):
        assert "hunter2" not in text
    # A running access point that only gets a new password: no "Access point: on -> on" line
    await mgr.change_settings(A, {"ap_config": {"enable": True, "security": "password", "password": "hunter2-other"}}, "u")
    assert mgr.events.entries[-1]["changes"] == [{"setting": "Access point security", "old": "password", "new": "new password"}]
    # Open again while it is open: nothing changed, so no line at all
    mgr.devices[A].update(ap=True, ap_config={"ssid": "Garden", "open": True, "range_extender": None})
    await mgr.change_settings(A, {"ap_config": {"enable": True, "security": "open", "accept_open": True}}, "u")
    assert mgr.events.entries[-1]["changes"] == []
    with pytest.raises(ValueError, match="range extender"):
        await mgr.change_settings(A, {"ap_config": {"enable": True, "security": "keep", "range_extender": True}}, "u")
    # "keep" only for a running access point with a password: an open one, one that is
    # off (open by default) or one whose protection is not reported is refused unwritten
    count = len(written)
    for ap, is_open in ((True, True), (False, True), (False, False), (True, None)):
        mgr.devices[A].update(ap=ap, ap_config={"ssid": "Garden", "open": is_open, "range_extender": None})
        with pytest.raises(ValueError, match="Choose a password or an open access point"):
            await mgr.change_settings(A, {"ap_config": {"enable": True, "security": "keep"}}, "u")
    assert len(written) == count
    mgr.devices[A].update(ap=True, ap_config={"ssid": "Garden", "open": False, "range_extender": None})
    await mgr.change_settings(A, {"ap_config": {"enable": True, "security": "keep", "ssid": "Yard"}}, "u")
    assert written[-1]["ap_config"] == {"enable": True, "ssid": "Yard", "security": "keep"}
    mgr.devices[A]["gen"] = 1
    with pytest.raises(ValueError):
        await mgr.change_settings(A, {"ap_config": {"enable": False}}, "u")


# Readable texts of a refused access point form (shelly.ap_refusal), the device's answer in brackets
AP_OPEN_REFUSED = ("An open access point is no longer possible on this Shelly once a password was set – use a password"
                   " instead (device answer: {})")
AP_INVALID = "The Shelly refused these access point settings as invalid (device answer: {})"


@pytest.mark.parametrize(("text", "open_requested", "had_password", "expected"), [
    ("Device reports: Invalid argument (code -103)", True, True,
     AP_OPEN_REFUSED.format("Invalid argument (code -103)")),
    ("Device reports: Failed precondition (code -109)", True, True,
     AP_OPEN_REFUSED.format("Failed precondition (code -109)")),
    ("Device reports: code -103", True, True, AP_OPEN_REFUSED.format("code -103")),
    ("The Shelly rejected the password", True, True, "The Shelly rejected the password"),
    ("Device reports: Invalid argument (code -103)", False, True, AP_INVALID.format("Invalid argument (code -103)")),
    ("Device reports: Invalid argument (code -103)", True, False, AP_INVALID.format("Invalid argument (code -103)")),
    ("Device reports: code -103", False, False, AP_INVALID.format("code -103")),
    ("Device reports: x (code -113)", False, True, "Device reports: x (code -113)"),
    ("Device reports: out of memory", True, True, "Device reports: out of memory"),
    ("Device reports: code -103 later", False, False, "Device reports: code -103 later"),
    ("Invalid argument (code -103)", True, True, "Invalid argument (code -103)"),
])
def test_access_point_refusal_text(text, open_requested, had_password, expected):
    """A coded refusal of an open access point that had a password names the kept password
    (any code: the Shelly docs name none); another -103 names the settings as invalid; any
    other text (no device answer, no code, another code) stays as it is."""
    assert shelly.ap_refusal(text, open_requested, had_password) == expected


async def test_access_point_refusal_comes_from_the_device_answer(monkeypatch):
    """The text ap_refusal reads is the one a refused Wifi.SetConfig raises (_rpc, device_error)."""
    async def call(*_args, **_kwargs):
        return 200, {"id": 1, "error": {"code": -103, "message": "Invalid argument"}}

    monkeypatch.setattr(shelly, "_call", call)
    form = shelly.validate_settings({"ap_config": {"enable": True, "security": "open", "accept_open": True}}, [])
    with pytest.raises(ShellyError) as err:
        await shelly.write_settings(None, 2, "http://1.2.3.4", form)
    assert shelly.ap_refusal(str(err.value), True, True) == AP_OPEN_REFUSED.format("Invalid argument (code -103)")


async def test_access_point_open_refused_after_a_password(client, mgr, net, monkeypatch):
    """The Shelly refuses an open access point while it reported one with a password: the
    readable text is raised, logged in full and answered with 409; a refused password form
    gets the -103 text; sign-in errors, other refusals and a form sent together with other
    settings keep their kind and text; nothing is read back after a refusal."""
    await mgr.scan()  # the device's refusal comes as shelly.DeviceError (see shelly._rpc)
    refusal: list[Exception] = [
        shelly.DeviceError("Device reports: Invalid argument (code -103)", -103, "Invalid argument")
    ]
    reads = []

    async def write(*_args, **_kwargs):
        raise refusal[0]

    async def read(*_args, **_kwargs):
        reads.append(1)
        return {}

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    mgr.devices[A].update(ap=True, ap_config={"ssid": "Garden", "open": False, "range_extender": None})
    open_form = {"ap_config": {"enable": True, "security": "open", "accept_open": True}}
    with pytest.raises(ShellyError, match="^An open access point is no longer possible") as err:
        await mgr.change_settings(A, open_form, "u")
    assert type(err.value) is ShellyError and isinstance(err.value.__cause__, ShellyError)
    entry = mgr.events.entries[-1]
    assert entry["kind"] == "setting" and entry["ok"] is False
    assert entry["error"] == AP_OPEN_REFUSED.format("Invalid argument (code -103)")
    # A long device message stays in the log entry in full
    long_answer = "x" * 160 + " (code -109)"
    refusal[0] = shelly.DeviceError(f"Device reports: {long_answer}", -109, "x" * 160)
    with pytest.raises(ShellyError):
        await mgr.change_settings(A, open_form, "u")
    assert mgr.events.entries[-1]["error"] == AP_OPEN_REFUSED.format(long_answer)
    # Without a message the device answer is the bare code
    refusal[0] = shelly.DeviceError("Device reports: code -103", -103, "")
    with pytest.raises(ShellyError, match=re.escape(AP_OPEN_REFUSED.format("code -103"))):
        await mgr.change_settings(A, open_form, "u")
    # A refused password form: the -103 text
    refusal[0] = shelly.DeviceError("Device reports: Invalid argument (code -103)", -103, "Invalid argument")
    password_form = {"ap_config": {"enable": True, "security": "password", "password": "secret 12"}}
    with pytest.raises(ShellyError, match=re.escape(AP_INVALID.format("Invalid argument (code -103)"))):
        await mgr.change_settings(A, password_form, "u")
    # A sign-in error and another code of a password form pass unchanged
    for form, error in ((open_form, shelly.AuthError("The Shelly rejected the password")),
                        (password_form, shelly.DeviceError("Device reports: x (code -113)", -113, "x"))):
        refusal[0] = error
        with pytest.raises(ShellyError) as err:
            await mgr.change_settings(A, form, "u")
        assert err.value is error and mgr.events.entries[-1]["error"] == str(error)
    # With another setting in the same request the refusal may belong to that call: its text stays
    refusal[0] = shelly.DeviceError("Device reports: Invalid argument (code -103)", -103, "Invalid argument")
    with pytest.raises(ShellyError) as err:
        await mgr.change_settings(A, {"name": "Garden", **open_form}, "u")
    assert err.value is refusal[0] and mgr.events.entries[-1]["error"] == str(refusal[0])
    assert reads == []
    # The UI answer: 409 with the readable text
    refusal[0] = shelly.DeviceError("Device reports: Invalid argument (code -103)", -103, "Invalid argument")
    r = await client.post(f"/api/devices/{A}/settings", json=open_form, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 409 and AP_OPEN_REFUSED.format("Invalid argument (code -103)") in await r.text()


# ---------------------------------------------------------------------------------- One setting, several devices


@pytest.fixture
async def boxes(mgr, net, monkeypatch):
    """Checked devices A, B, C whose settings live in a fake box per address: a write
    stores the value (unless keep), may ask for a restart or fail; the read-back returns
    the box (or fails with read_error). Counts the writes running at the same time."""
    await mgr.scan()
    by_origin = {f"http://{d[1]}": i for i, d in net.devices.items()}
    box = {
        i: {"values": {"shelly_name": "plus1", "ntp": "time.local", "eco": False, "ap": False, "ble": False,
                       "cloud": True, "debug_ws": False, "outputs": []},
            "restart": False, "keep": False, "fail": None, "read_error": None, "written": []}
        for i in net.devices
    }
    running = {"now": 0, "max": 0}

    async def write(_session, _gen, origin, changes, _auth=None):
        item = box[by_origin[origin]]
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await asyncio.sleep(0.02)
        running["now"] -= 1
        if item["fail"] is not None:
            raise item["fail"]
        item["written"].append(changes)
        if not item["keep"]:
            item["values"].update(changes)
        return item["restart"]

    async def read(_session, _gen, origin, *_args, **_kwargs):
        item = box[by_origin[origin]]
        if item["read_error"] is not None:
            raise item["read_error"]
        return dict(item["values"])

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    for dev_id in (A, B, C):
        mgr.devices[dev_id].update(box[dev_id]["values"])
    return {"box": box, "running": running}


@pytest.mark.parametrize(
    ("setting", "value", "devices", "confirm", "text"),
    [
        ("name", "x", [A], True, "Unknown setting"),
        (["eco"], True, [A], True, "Unknown setting"),
        ("eco", True, [A], "true", "Confirmation required"),
        ("ap", True, [A], True, "The access point can only be turned off on multiple devices"),
        ("ap", None, [A], True, "The access point can only be turned off on multiple devices"),
        ("eco", "on", [A], True, "Invalid eco mode (true or false)"),
        ("ntp", "not a host!", [A], True, "Invalid NTP server"),
        ("eco", True, [], True, "Choose at least one device"),
        ("eco", True, A, True, "Choose at least one device"),
        ("eco", True, [A] * 501, True, "Choose at least one device"),
        ("eco", True, [A, "f" * 32], True, "Unknown device in the selection"),
        ("eco", True, [A, 5], True, "Unknown device in the selection"),
    ],
)
async def test_set_settings_refuses_an_invalid_request_as_a_whole(mgr, boxes, setting, value, devices, confirm, text):
    """Checked in the contract order before any device is contacted: nothing written, nothing logged."""
    before = len(mgr.events.entries)
    with pytest.raises(ValueError, match=re.escape(text)):
        await mgr.set_settings(setting, value, devices, confirm=confirm, user="u")
    assert all(not b["written"] for b in boxes["box"].values()) and len(mgr.events.entries) == before


async def test_set_settings_sets_each_device_and_writes_one_log_entry(mgr, boxes):
    """eco on A (asks for a restart), B (accepts but keeps the old value) and C (refuses):
    each device on its own, in parallel up to max_parallel_installs, duplicates once; one
    log entry for the run (findings sorted by name, detail without "– nothing changed"),
    no entry per device, no restart sent."""
    box = boxes["box"]
    box[A]["restart"] = True
    box[B]["keep"] = True
    box[C]["fail"] = ShellyError("Device refused it")
    before = len(mgr.events.entries)
    results = await mgr.set_settings("eco", True, [A, B, C, A], confirm=True, user="admin")
    assert results == [
        {"id": A, "name": "Kitchen", "result": "ok", "message": "", "restart_required": True},
        {"id": B, "name": "Hall", "result": "error", "restart_required": False,
         "message": "The Shelly accepted the request but did not apply it (read back: off) – nothing changed"},
        {"id": C, "name": "Garage", "result": "error", "restart_required": False,
         "message": "Device refused it – nothing changed"},
    ]
    assert box[A]["written"] == [{"eco": True}] and box[B]["written"] == [{"eco": True}]
    assert boxes["running"]["max"] == OPTIONS["max_parallel_installs"]
    assert len(mgr.events.entries) == before + 1 and not mgr.restarting
    entry = mgr.events.entries[-1]
    assert {k: entry[k] for k in ("kind", "severity", "event", "setting", "value", "devices", "changed", "failed",
                                  "skipped", "result", "user")} == {
        "kind": "setting", "severity": "warning", "event": "run", "setting": "Eco mode", "value": "on", "devices": 3,
        "changed": 1, "failed": 2, "skipped": 0, "result": "1 changed · 2 failed", "user": "admin"}
    assert entry["findings"] == [
        {"device": "Garage", "result": "error", "old": "off", "new": "on", "restart_required": None,
         "detail": "Device refused it"},
        {"device": "Hall", "result": "error", "old": "off", "new": "on", "restart_required": None,
         "detail": "The Shelly accepted the request but did not apply it (read back: off)"},
        {"device": "Kitchen", "result": "ok", "old": "off", "new": "on", "restart_required": True, "detail": None},
    ]
    assert mgr.devices[A]["eco"] is True and mgr.devices[B]["eco"] is False


async def test_set_settings_writes_a_device_that_has_the_value_already(mgr, boxes):
    """A ticked device with the target value is written again (no skip); all changed is a success."""
    results = await mgr.set_settings("cloud", True, [A, B], confirm=True, user="u")
    assert [r["result"] for r in results] == ["ok", "ok"]
    assert boxes["box"][A]["written"] == [{"cloud": True}]
    entry = mgr.events.entries[-1]
    assert (entry["severity"], entry["result"], entry["setting"], entry["value"]) == ("success", "2 changed", "Cloud", "on")
    assert entry["findings"][0]["old"] == "on" and entry["findings"][0]["restart_required"] is None


async def test_set_settings_skips_devices_that_do_not_fit(mgr, boxes):
    """Bluetooth off: a busy device, one with Bluetooth automatic and one without Bluetooth
    are skipped with their reason – nothing is written; only skipped is a warning."""
    mgr.restarting[A] = asyncio.Event()
    mgr.devices[B]["ble"] = shelly.AUTO
    mgr.devices[C]["ble"] = shelly.UNSUPPORTED
    results = await mgr.set_settings("ble", False, [A, B, C], confirm=True, user="u")
    assert [(r["result"], r["message"]) for r in results] == [
        ("skipped", manager_core.BLOCKER_TEXTS["restarting"]),
        ("skipped", "Bluetooth runs automatically – no switch"),
        ("skipped", "not supported by this device"),
    ]
    assert all(not b["written"] for b in boxes["box"].values())
    entry = mgr.events.entries[-1]
    assert (entry["severity"], entry["result"], entry["skipped"]) == ("warning", "0 changed · 3 skipped", 3)
    hall = next(f for f in entry["findings"] if f["device"] == "Hall")
    assert hall == {"device": "Hall", "result": "skipped", "old": "auto", "new": "off", "restart_required": None,
                    "detail": "Bluetooth runs automatically – no switch"}


async def test_set_settings_unconfirmed_and_unexpected_errors_stay_per_device(mgr, boxes, caplog):
    """NTP server (trimmed): a change that cannot be read back and an unexpected error are
    errors of their device; nothing changed and something failed is an error entry."""
    box = boxes["box"]
    box[A]["read_error"] = ShellyError("Device not reachable")
    box[B]["fail"] = RuntimeError("odd answer")
    results = await mgr.set_settings("ntp", " pool.ntp.org ", [A, B], confirm=True, user="u")
    assert results[0]["message"] == "Sent, but the Shelly could not be read back – check it again"
    assert results[1]["result"] == "error" and results[1]["message"].startswith("Unexpected error (RuntimeError")
    assert box[A]["written"] == [{"ntp": "pool.ntp.org"}]
    entry = mgr.events.entries[-1]
    assert (entry["severity"], entry["result"], entry["value"], entry["setting"]) == (
        "error", "0 changed · 2 failed", "pool.ntp.org", "NTP server")
    assert entry["findings"][1]["old"] == "time.local" and "Traceback" in caplog.text


async def test_set_settings_turns_the_access_point_off(mgr, boxes):
    """The access point can be turned off on several devices; a Gen1 device is skipped."""
    mgr.devices[B]["gen"] = 1
    boxes["box"][A]["values"]["ap"] = mgr.devices[A]["ap"] = True
    results = await mgr.set_settings("ap", False, [A, B], confirm=True, user="u")
    assert [r["result"] for r in results] == ["ok", "skipped"]
    assert results[1]["message"] == "not on Gen 1"
    assert boxes["box"][A]["written"] == [{"ap": False}] and mgr.devices[A]["ap"] is False


async def test_set_settings_sends_nothing_to_devices_asleep_unreachable_or_with_an_error(mgr, boxes):
    """A battery device asleep, a device not reachable and one with an error at the last check
    are skipped with their reason (health_blocker, also in the state of every device) – no
    request reaches them; the reasons come after the fit of the setting itself."""
    mgr.devices[A]["status"] = manager_core.STATUS_ASLEEP
    mgr.devices[B]["unreachable"] = True
    mgr.devices[C].update(status=manager_core.STATUS_ERROR, device_failed=True)
    state = {d["id"]: d for d in mgr.public_state()["devices"]}
    assert [state[i]["health_blocker"] for i in (A, B, C)] == ["asleep", "unreachable", "device_error"]
    assert state[A]["setting_blocker"]["eco"] == "asleep" and state[C]["setting_blocker"]["cloud"] == "device_error"
    results = await mgr.set_settings("eco", True, [A, B, C], confirm=True, user="u")
    assert [(r["result"], r["message"]) for r in results] == [
        ("skipped", "battery device asleep – wake it up and check it first"),
        ("skipped", "not reachable at the last check – check it first"),
        ("skipped", "error at the last check – check it first"),
    ]
    assert all(not b["written"] for b in boxes["box"].values())
    mgr.devices[A]["ble"] = shelly.AUTO
    assert mgr.setting_step(A, "ble") == "ble_auto"
    mgr.devices[A]["status"] = manager_core.STATUS_CURRENT
    assert view_health(mgr, A) is None


async def test_only_an_error_of_the_device_itself_at_the_last_check_blocks_a_run(mgr, net):
    """An error of the Shelly update server at the last check (no answer, a full disk) leaves the
    device selectable for a run (no health_blocker); an error of the device itself (a refused
    password) makes it "not possible" (device_error) until a check succeeds; a failed installation
    is no error of the device at its last check."""
    net.offer_error = TimeoutError()
    await mgr.scan()
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"].startswith("Shelly update server: ")
    assert view_health(mgr, A) is None and dev["device_failed"] is False
    net.offer_error = OSError(28, "No space left on device")
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_ERROR and view_health(mgr, A) is None
    net.offer_error = None
    net.settings_error = shelly.AuthError("The Shelly rejected the password")
    await mgr.check_device(A)
    assert dev["status"] == manager_core.STATUS_ERROR and view_health(mgr, A) == "device_error"
    assert mgr.setting_steps(A)["cloud"] == "device_error"
    net.settings_error = None
    await mgr.check_device(A)
    assert view_health(mgr, A) is None and "device_failed" not in dev
    dev["device_failed"] = True  # as if left by an earlier check
    mgr._install_failed(dev, None, False, "Installation failed")
    assert dev["status"] == manager_core.STATUS_ERROR and view_health(mgr, A) is None


def view_health(mgr, device_id):
    """health_blocker of the device as api/state delivers it."""
    return next(d for d in mgr.public_state()["devices"] if d["id"] == device_id)["health_blocker"]


async def test_set_settings_takes_an_empty_ntp_server_that_was_read(mgr, boxes):
    """An NTP server without a value after a successful read of the settings is empty and fits
    (it can be set); never read, it stays unknown – like any other setting without a value."""
    dev = mgr.devices[A]
    dev["ntp"] = boxes["box"][A]["values"]["ntp"] = None
    dev["settings_at"] = 1
    assert mgr.setting_step(A, "ntp") is None
    results = await mgr.set_settings("ntp", "pool.ntp.org", [A], confirm=True, user="u")
    assert results[0]["result"] == "ok" and mgr.events.entries[-1]["findings"][0]["old"] is None
    dev.pop("settings_at")
    dev["ntp"] = None
    assert mgr.setting_step(A, "ntp") == "unknown_value"
    dev["settings_at"], dev["eco"] = 1, None
    assert mgr.setting_step(A, "eco") == "unknown_value"


async def test_a_running_settings_write_holds_the_device(mgr, boxes, monkeypatch):
    """While settings are written to a device it is busy ("setting"): installation, restart
    and another change are refused, another device stays free; the hold ends with the write,
    also after an error."""
    started, release = asyncio.Event(), asyncio.Event()

    async def hanging(_session, _gen, _origin, _changes, _auth=None):
        started.set()
        await release.wait()
        raise ShellyError("Device refused it")

    monkeypatch.setattr(shelly, "write_settings", hanging)
    task = asyncio.create_task(mgr.change_settings(A, {"eco": True}, user="u"))
    await started.wait()
    text = manager_core.BLOCKER_TEXTS[manager_core.BLOCK_SETTING]
    assert mgr.device_busy(A) == "setting" and mgr.install_blocker(A) == "setting" and mgr.device_busy(B) is None
    assert view_health(mgr, A) is None
    with pytest.raises(ShellyError, match=text):
        await mgr.restart_device(A)
    with pytest.raises(ShellyError, match=text):
        await mgr.change_settings(A, {"eco": False}, user="u")
    results = await mgr.set_settings("cloud", False, [A], confirm=True, user="u")
    assert (results[0]["result"], results[0]["message"]) == ("skipped", text)
    release.set()
    with pytest.raises(ShellyError, match="Device refused it"):
        await task
    assert mgr.device_busy(A) is None and not mgr.setting_actions
