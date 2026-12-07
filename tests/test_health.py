"""Device health: Wi-Fi signal, running time, device temperature, overtemperature and battery read
now in one request (shelly.device_health, Manager.device_health, POST /api/devices/{id}/health).

All HA/Shelly traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import logging

import aiohttp
import manager_core
import manager_devices
import pytest
import shelly
from conftest import A, B
from fake_shelly import FakeGen1, FakeShelly
from helpers import OtherShelly
from shelly import ShellyError
from test_device_transport import FakeDevice, gen1_http, rpc_by_method

REAL_DEVICE_INFO = shelly.device_info  # the real one: the net fixture replaces it in every test


def hdr(c):
    """Headers of a valid write request."""
    return {"X-CSRF-Token": c.csrf}


def gen2_http(device):
    """/rpc route of the in-memory FakeShelly behind real HTTP (id echoed, an unknown method 404)."""
    async def answer(_request, body):
        try:
            result = await device.rpc(body["method"], body.get("params"))
        except shelly.UnsupportedError:
            return rpc_by_method({})(_request, body)
        return {"id": body["id"], "src": "shellyplus1-a8032ab12345", "result": result}
    return answer


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


@pytest.fixture
def status_api(monkeypatch):
    """Fake _rpc/_device_json answering Shelly.GetStatus and /status from a dict; the calls are recorded."""
    calls, answers = [], {}

    async def rpc(_session, _origin, method, params=None, auth=None):
        calls.append(method)
        return answers[method]

    async def device_json(_session, _origin, path, auth=None, params=None):
        calls.append(path)
        return answers[path]

    monkeypatch.setattr(shelly, "_rpc", rpc)
    monkeypatch.setattr(shelly, "_device_json", device_json)
    return calls, answers


# ---------------------------------------------------------------- Reading (shelly.device_health)


async def test_gen2_health_over_http(session):
    """Gen2+: one Shelly.GetStatus over the real transport gives signal, running time and the
    temperature of the switch (one decimal)."""
    device = FakeShelly()
    async with FakeDevice(routes={"/rpc": gen2_http(device)}) as dev:
        health = await shelly.device_health(session, 2, dev.origin)
    assert health == {"rssi": -62, "uptime": 5000, "temperature": 41.4}
    assert device.calls == ["Shelly.GetStatus"]


async def test_gen1_health_over_http(session):
    """Gen1: one /status over the real transport gives signal, running time and the device's
    own temperature; no overtemperature reported, so the key is left out."""
    device = FakeGen1()
    async with FakeDevice(gen=1, routes={"*": gen1_http(device)}) as dev:
        health = await shelly.device_health(session, 1, dev.origin)
    assert health == {"rssi": -71, "uptime": 86400, "temperature": 52.0}
    assert [path for path, _pairs in device.calls] == ["/status"]


async def test_highest_channel_and_overtemperature(status_api):
    """Several channels: the highest internal temperature counts; "overtemp" in the errors of
    one of them is reported. Sensor components (temperature:n of an add-on) and components
    without an own temperature (pm1, em) are left out."""
    _calls, answers = status_api
    answers["Shelly.GetStatus"] = {
        "sys": {"uptime": 12},
        "switch:0": {"temperature": {"tC": 48.2}},
        "switch:1": {"temperature": {"tC": 63.55}, "errors": ["overtemp", "overpower"]},
        "cover:0": {"temperature": {"tC": 51.0}},
        "temperature:100": {"tC": 99.0},  # external probe of the add-on
        "pm1:0": {"apower": 4.0},
        "em:0": {"errors": ["power_meter_failure"]},
    }
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {
        "uptime": 12, "temperature": 63.5, "overtemp": True
    }
    answers["Shelly.GetStatus"] = {"light:0": {"temperature": {"tC": 70}}, "rgbw:0": {"temperature": {"tC": 71.24}}}
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {"temperature": 71.2}
    answers["/status"] = {"temperature": 91.3, "overtemperature": True}
    assert await shelly.device_health(None, 1, "http://192.168.1.10") == {"temperature": 91.3, "overtemp": True}


async def test_missing_and_implausible_values_are_left_out(status_api):
    """A value that is missing, null, no number (also a bool) or outside its plausible range
    is left out; an answer without any usable value is an empty object."""
    _calls, answers = status_api
    answers["Shelly.GetStatus"] = {}
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {}
    answers["Shelly.GetStatus"] = {
        "sys": {"uptime": -5},
        "wifi": {"status": "got ip", "rssi": 12},
        "switch:0": {"temperature": {"tC": None}},
        "switch:1": {"temperature": {"tC": 400}},
        "switch:2": {"temperature": {"tC": "hot"}},
        "switch:3": {"temperature": {"tC": True}, "errors": "overtemp"},
        "devicepower:0": {"battery": {"percent": 140}},
    }
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {}
    answers["Shelly.GetStatus"] = {"sys": None, "wifi": [], "switch:0": "on", "devicepower:0": {"battery": None}}
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {}
    answers["/status"] = {
        "uptime": "long", "temperature": float("nan"), "overtemperature": "yes",
        "wifi_sta": {"connected": True, "rssi": "strong"}, "bat": {"value": -1},
    }
    assert await shelly.device_health(None, 1, "http://192.168.1.10") == {}


async def test_battery_devices(status_api):
    """Battery: Gen2+ devicepower battery.percent, Gen1 bat.value. The ambient temperature of a
    sensor device (Gen1 tmp, Gen2+ temperature:0) is no device temperature."""
    _calls, answers = status_api
    answers["Shelly.GetStatus"] = {
        "sys": {"uptime": 30},
        "wifi": {"status": "got ip", "rssi": -77.0},
        "temperature:0": {"tC": 21.5},
        "devicepower:0": {"battery": {"V": 5.9, "percent": 87}, "external": {"present": False}},
    }
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {"rssi": -77, "uptime": 30, "battery": 87}
    answers["/status"] = {
        "wifi_sta": {"connected": True, "rssi": -66},
        "tmp": {"value": 21.3, "units": "C", "tC": 21.3, "is_valid": True},
        "bat": {"value": 64, "voltage": 2.9},
    }
    assert await shelly.device_health(None, 1, "http://192.168.1.10") == {"rssi": -66, "battery": 64}


async def test_device_on_the_cable_has_no_signal(status_api):
    """A device on Ethernet (Wi-Fi not connected or not present) reports no rssi."""
    _calls, answers = status_api
    answers["Shelly.GetStatus"] = {
        "sys": {"uptime": 900},
        "eth": {"ip": "192.168.1.20"},
        "wifi": {"status": "disconnected", "rssi": -50},
        "switch:0": {"temperature": {"tC": 38.0}},
    }
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {"uptime": 900, "temperature": 38.0}
    answers["Shelly.GetStatus"] = {"sys": {"uptime": 900}, "eth": {"ip": "192.168.1.20"}}
    assert await shelly.device_health(None, 2, "http://192.168.1.10") == {"uptime": 900}
    answers["/status"] = {"wifi_sta": {"connected": False, "rssi": -50}, "uptime": 7}
    assert await shelly.device_health(None, 1, "http://192.168.1.10") == {"uptime": 7}


async def test_device_errors_over_the_real_transport(session):
    """An error the device answers (Gen2+ RPC error, Gen1 HTTP error) is raised as ShellyError."""
    async with FakeDevice(routes={"/rpc": rpc_by_method({})}) as dev:
        with pytest.raises(ShellyError):
            await shelly.device_health(session, 2, dev.origin)
    async with FakeDevice(gen=1, routes={}) as dev:
        with pytest.raises(ShellyError):
            await shelly.device_health(session, 1, dev.origin)


# ---------------------------------------------------------------- Manager.device_health


async def test_manager_reads_health_without_keeping_it(mgr, net, monkeypatch, caplog):
    """The manager compares the device first, then reads its health: the answer is neither
    stored in the device entry nor logged."""
    await mgr.scan()
    asked = []

    async def health(_session, gen, origin, auth=None):
        asked.append((gen, origin))
        return {"rssi": -60, "uptime": 99, "temperature": 45.5, "battery": 80}

    monkeypatch.setattr(shelly, "device_health", health)
    before = dict(mgr.devices[A])
    info_calls = net.info_calls
    with caplog.at_level(logging.DEBUG):
        result = await mgr.device_health(A)
    assert result == {"health": {"rssi": -60, "uptime": 99, "temperature": 45.5, "battery": 80}}
    assert asked == [(2, mgr.devices[A]["origin"])] and net.info_calls == info_calls + 1  # identity compared
    assert mgr.devices[A] == before
    assert not [r for r in caplog.records if "45.5" in r.getMessage() or "health" in r.getMessage().lower()]


async def test_manager_device_error_over_the_real_transport(mgr, net, monkeypatch):
    """A device that answers with an error: ShellyError reaches the caller (409 at the endpoint)."""
    await mgr.scan()

    async def known(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(shelly, "device_info", known)
    async with aiohttp.ClientSession() as session, FakeDevice(routes={"/rpc": rpc_by_method({})}) as dev:
        mgr.session = session
        mgr.devices[A]["origin"] = dev.origin
        with pytest.raises(ShellyError):
            await mgr.device_health(A)
        assert [r[3]["method"] for r in dev.requests] == ["Shelly.GetStatus"]


async def test_busy_device_is_refused(mgr, net, monkeypatch):
    """A device that is being restarted or installed is refused with the blocker text, without a request."""
    await mgr.scan()
    asked = []

    async def health(*_args, **_kwargs):
        asked.append(True)
        return {}

    monkeypatch.setattr(shelly, "device_health", health)
    mgr.restarting[A] = None
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RESTARTING]):
        await mgr.device_health(A)
    del mgr.restarting[A]
    mgr.installing.add(A)
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_INSTALLING]):
        await mgr.device_health(A)
    assert not asked


async def test_asleep_and_unreachable_devices_are_refused_without_a_request(mgr, net, monkeypatch):
    """A battery device asleep at the last check and a device that did not answer at the last
    check are refused with their own text before any request (no /shelly answer either)."""
    await mgr.scan()
    net.battery.add(A)
    await mgr.check_device(A)
    assert mgr.devices[A].get("battery") is True
    net.asleep.update({A, B})
    await mgr.check_device(A)
    await mgr.check_device(B)
    assert mgr.devices[A]["status"] == manager_core.STATUS_ASLEEP
    assert mgr.devices[B]["unreachable"] is True
    asked = []

    async def health(*_args, **_kwargs):
        asked.append(True)
        return {}

    monkeypatch.setattr(shelly, "device_health", health)
    info_calls = net.info_calls
    with pytest.raises(ShellyError, match=f"^{manager_devices.HEALTH_ASLEEP}$"):
        await mgr.device_health(A)
    with pytest.raises(ShellyError, match=f"^{manager_devices.HEALTH_UNREACHABLE}$"):
        await mgr.device_health(B)
    assert not asked and net.info_calls == info_calls


@pytest.mark.parametrize("gen", [1, 2], ids=["gen1-basic", "gen2-digest"])
async def test_another_shelly_is_refused(mgr, net, monkeypatch, gen):
    """Another Shelly at the address: after a check found it, refused before any request; found
    only now, its /shelly answer is read once over the real transport and nothing signed is sent."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev["gen"] = gen
    realm = "shelly-A" if gen >= 2 else None
    mgr.credentials.store(A, mgr.credentials.candidate(gen, realm, "secret-pw"))
    foreign = {"gen": gen, "id": realm, "mac": "FFFFFFFFFFFF", "type": "SHSW-1", "auth": True, "auth_en": True}
    async with aiohttp.ClientSession() as session, OtherShelly(foreign, realm) as other:
        mgr.session = session
        monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
        dev["origin"] = other.origin
        with pytest.raises(shelly.OtherDeviceError, match=f"^{shelly.ANOTHER_SHELLY}$"):
            await mgr.device_health(A)
        assert other.requests == [("GET", "/shelly", None)] and not other.signed
        manager_core.note_other_shelly(dev)  # what a check notes when it finds another Shelly
        assert mgr.edit_blocker(A) == manager_core.BLOCK_OTHER_SHELLY
        with pytest.raises(shelly.OtherDeviceError, match=f"^{shelly.ANOTHER_SHELLY}$"):
            await mgr.device_health(A)
        assert len(other.requests) == 1  # refused by the finding of the check, without a request


# ---------------------------------------------------------------- POST /api/devices/{id}/health


async def test_http_device_health(client, mgr, net, monkeypatch):
    """POST with the CSRF token (it contacts the Shelly): {"health": {...}}; GET is not allowed,
    no token is 403 without a request, a refusal of the manager or an error of the device is 409
    with its text."""
    await mgr.scan()
    asked = []

    async def health(*_args, **_kwargs):
        asked.append(True)
        return {"rssi": -71, "uptime": 3600, "temperature": 40.1, "overtemp": True}

    monkeypatch.setattr(shelly, "device_health", health)
    assert (await client.get(f"/api/devices/{A}/health")).status == 405
    assert (await client.post(f"/api/devices/{A}/health", json={})).status == 403
    assert not asked
    r = await client.post(f"/api/devices/{A}/health", json={}, headers=hdr(client))
    assert r.status == 200
    assert await r.json() == {"health": {"rssi": -71, "uptime": 3600, "temperature": 40.1, "overtemp": True}}

    async def failing(*_args, **_kwargs):
        raise ShellyError("Device reports: no handler")

    monkeypatch.setattr(shelly, "device_health", failing)
    r = await client.post(f"/api/devices/{A}/health", json={}, headers=hdr(client))
    assert r.status == 409 and await r.text() == "Device reports: no handler"
    mgr.devices[A]["unreachable"] = True
    r = await client.post(f"/api/devices/{A}/health", json={}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_devices.HEALTH_UNREACHABLE
