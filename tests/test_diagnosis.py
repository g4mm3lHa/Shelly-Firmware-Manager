"""Diagnosis and orientation: the connection test of the download server (manager,
download server route, API), "Try again" of a device that did not answer, the text for a
bug ticket (masking), the card "Getting started" and the areas of Home Assistant
(column, schedules).

No connection is opened: the device requests are replaced per test."""

import json

import data_paths
import diagnostics
import download_server
import manager
import pytest
import shelly
import timetable
from aiohttp.test_utils import TestClient, TestServer
from conftest import OPTIONS, A, B, C
from helpers import make_manager
from shelly import ShellyError

URL = OPTIONS["download_base_url"].rstrip("/")


def fetching(mgr, answer_code=200, client=None, error=None, calls=None):
    """shelly.fetch_test of a device that fetches the test address from the download
    server (as client, default its own address) and reports answer_code; error: raised
    instead (the device could not make the request)."""

    async def fetch(_session, origin, url, _auth=None):
        if calls is not None:
            calls.append((origin, url))
        if error is not None:
            raise error
        token = url.rsplit("/", 1)[1]
        assert url.startswith(URL + "/connection-test/")
        mgr.test_fetched(token, client or origin.split("//")[1], True)
        return {"code": answer_code, "message": "OK"}

    return fetch


async def test_connection_test_reachable(mgr, monkeypatch):
    """The device fetches the test address once: reachable, stored, logged, in the state."""
    await mgr.scan()
    calls = []
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr, calls=calls))
    result = await mgr.run_connection_test(A, "alice")
    assert result["ok"] is True and result["device"] == "Kitchen" and result["ip"] == "192.168.1.10"
    assert result["url"] == URL and result["error"] is None and len(calls) == 1
    assert mgr.public_state()["connection_test"]["ok"] is True
    entry = mgr.events.entries[-1]
    assert (entry["kind"], entry["ok"], entry["user"]) == ("connection", True, "alice")
    assert mgr._test is None  # the test address is gone again


async def test_connection_test_failures(mgr, monkeypatch):
    """No connection (the device's -104), another server answering, a request from
    another address: not reachable, with the reason."""
    await mgr.scan()
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr, error=ShellyError("Device reports: Deadline Exceeded (code -104)")))
    result = await mgr.run_connection_test(A)
    assert result["ok"] is False and "timeout after" in result["error"] and "Shelly code -104" in result["error"]
    raw = "Device reports: -1: Connection error: -14 (code -114)"
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr, error=ShellyError(raw)))
    result = await mgr.run_connection_test(A)
    assert result["error"] == f"No connection to {URL}: connection error (Shelly code -114 / -14)"
    assert result["detail"] == raw and mgr.events.entries[-1]["detail"] == raw  # raw text: log only

    async def other_server(_session, _origin, _url, _auth=None):
        return {"code": 404, "message": "Not Found"}

    monkeypatch.setattr(shelly, "fetch_test", other_server)
    assert "Another web server answered" in (await mgr.run_connection_test(A))["error"]
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr, client="192.168.1.250"))
    result = await mgr.run_connection_test(A)
    assert result["ok"] is False and "from 192.168.1.250" in result["error"]
    assert mgr.events.entries[-1]["severity"] == "error"


def test_fetch_error_texts():
    """The device's error (message and code) becomes a readable text with its codes; other texts stay."""
    url = "http://192.168.1.20:8098"
    assert shelly.fetch_error("Device reports: -1: Connection error: -14 (code -114)", url) == (
        f"No connection to {url}: connection error (Shelly code -114 / -14)"
    )
    assert shelly.fetch_error("Device reports: Deadline Exceeded (code -104)", url) == (
        f"No connection to {url}: timeout after {shelly.FETCH_TEST_TIMEOUT_S} s (Shelly code -104)"
    )
    assert shelly.fetch_error(f"Device reports: {shelly.device_error({'code': -104, 'message': '-104: Timed out'})}", url) == (
        f"No connection to {url}: timeout after {shelly.FETCH_TEST_TIMEOUT_S} s (Shelly code -104)"
    )
    assert shelly.fetch_error("Device reports: Invalid argument (code -103)", url) == (
        f"The device could not fetch {url} (Shelly code -103)"
    )
    assert shelly.fetch_error("Password required", url) == "Password required"
    assert shelly.fetch_error("Device reports: code -104 (code -104) x", url) == "Device reports: code -104 (code -104) x"


async def test_connection_test_tries_the_next_device(mgr, monkeypatch):
    """Without a chosen device: a device that does not answer is skipped (at most three)."""
    await mgr.scan()
    tried = []

    async def fetch(_session, origin, url, _auth=None):
        tried.append(origin)
        if len(tried) == 1:
            raise TimeoutError()
        mgr.test_fetched(url.rsplit("/", 1)[1], origin.split("//")[1], True)
        return {"code": 200, "message": "OK"}

    monkeypatch.setattr(shelly, "fetch_test", fetch)
    result = await mgr.run_connection_test(None)
    assert result["ok"] is True and len(tried) == 2


async def test_connection_test_skips_another_shelly_at_the_address(net, mgr, monkeypatch):
    """Without a chosen device: another Shelly at the address of the first device (another MAC
    address in its /shelly answer) is not asked to fetch anything; it counts as no answer of
    that device and the next one runs the test."""
    await mgr.scan()
    first = mgr.test_devices()[0]
    net.other_device[first] = {"mac": "FFFFFFFFFFFF"}
    tried = []
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr, calls=tried))
    result = await mgr.run_connection_test(None)
    assert result["ok"] is True and result["device"] != mgr.devices[first]["name"]
    assert len(tried) == 1 and tried[0][0] != mgr.devices[first]["origin"]


async def test_connection_test_refusals(net, mgr, monkeypatch):
    """Not without a usable download base URL, a known Gen2+ device, nor twice at once."""
    with pytest.raises(ShellyError, match="run a check first"):
        await mgr.run_connection_test(None)
    await mgr.scan()
    with pytest.raises(ShellyError, match="cannot run the test"):
        await mgr.run_connection_test("f" * 32)
    mgr._test = {"token": "0" * 32, "ip": "x", "fetched": False, "from": set()}
    with pytest.raises(ShellyError, match="already running"):
        await mgr.run_connection_test(A)
    mgr._test = None
    unset = make_manager(net, download_base_url="")
    with pytest.raises(ShellyError, match="Installations are disabled"):
        await unset.run_connection_test(None)


async def test_a_changed_url_drops_the_shown_result(mgr, monkeypatch):
    """The result belongs to the address it was made with."""
    await mgr.scan()
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr))
    await mgr.run_connection_test(A)
    mgr.download_base = "http://192.168.1.3:8098"
    assert mgr.public_state()["connection_test"] is None


async def test_download_server_test_address(mgr):
    """The test address answers only during a test, only to its device, once; HEAD does
    not use it up; it never serves a file."""
    token = "a" * 32
    async with TestClient(TestServer(download_server.build_download_app(mgr))) as dl:
        assert (await dl.get(f"/connection-test/{token}")).status == 404  # no test running
        mgr._test = {"token": token, "ip": "127.0.0.1", "fetched": False, "from": set()}
        assert (await dl.get("/connection-test/" + "b" * 32)).status == 404  # wrong token
        assert (await dl.head(f"/connection-test/{token}")).status == 200
        answer = await dl.get(f"/connection-test/{token}")
        assert answer.status == 200 and (await answer.text()) == download_server.TEST_ANSWER
        assert "sandbox" in answer.headers["Content-Security-Policy"]
        assert (await dl.get(f"/connection-test/{token}")).status == 404  # only once
        mgr._test = {"token": token, "ip": "192.168.1.10", "fetched": False, "from": set()}
        assert (await dl.get(f"/connection-test/{token}")).status == 404  # another address
        assert mgr._test["from"] == {"127.0.0.1"}
        assert (await dl.get("/connection-test/../" + token)).status == 404


async def test_connection_test_over_http(client, mgr, monkeypatch):
    """POST /api/settings/connection-test: the result; a bad device ID is refused."""
    await mgr.scan()
    monkeypatch.setattr(shelly, "fetch_test", fetching(mgr))
    headers = {"X-CSRF-Token": client.csrf}
    answer = await client.post("/api/settings/connection-test", json={"device": None}, headers=headers)
    assert answer.status == 200 and (await answer.json())["ok"] is True
    bad = await client.post("/api/settings/connection-test", json={"device": "../x"}, headers=headers)
    assert bad.status == 400


# ---------------------------------------------------------------- "Try again"


async def test_probe_of_a_device_that_did_not_answer(mgr, net, monkeypatch):
    """Address from Home Assistant, port, answer – each with its result; nothing changes."""
    net.asleep.add(A)  # the fake raises TimeoutError: no answer at all
    await mgr.scan()
    assert mgr.devices[A]["unreachable"] is True and mgr.devices[B].get("unreachable") is None
    net.unreachable.add(B)  # an answer that is an error: not "unreachable"
    await mgr.check_device(B)
    assert mgr.devices[B]["unreachable"] is False
    opened = []

    async def port_open(ip, port):
        opened.append((ip, port))
        raise TimeoutError()

    monkeypatch.setattr(shelly, "port_open", port_open)
    steps = await mgr.probe_device(A)
    assert steps["address"] == {"state": "ok", "ip": "192.168.1.10", "moved": False}
    assert steps["port"]["state"] == "error" and "no answer after" in steps["port"]["text"]
    assert steps["device"]["state"] == "skipped" and opened == [("192.168.1.10", 80)]

    async def port_ok(_ip, _port):
        return 0.01

    async def answers(_session, _origin):
        return 0.2

    monkeypatch.setattr(shelly, "port_open", port_ok)
    monkeypatch.setattr(shelly, "answers", answers)
    steps = await mgr.probe_device(A)
    assert steps["port"]["state"] == "ok" and steps["device"] == {"state": "ok", "seconds": 0.2}
    assert mgr.devices[A]["status"] == "error"  # no check, no change
    net.removed.add(A)
    assert (await mgr.probe_device(A))["address"]["state"] == "error"
    mgr.reloading.add(A)  # work on the device: "Try again" is greyed out and refused
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == A)["probe_blocker"] == "reloading"
    with pytest.raises(shelly.ShellyError, match="reloaded"):
        await mgr.probe_device(A)


async def test_probe_of_a_device_switched_to_https(mgr, net, monkeypatch):
    """A device switched to HTTPS while Home Assistant still reports http at its IP: not
    moved, the port of its https origin is tested and the answer is asked there (with its
    pin: without one the certificate error is the result, never "not reachable"). A new IP
    is "moved" and tested at the address Home Assistant reports."""
    net.https[B] = bytes(range(32))
    await mgr.scan()
    assert mgr.devices[B]["origin"] == "https://192.168.1.11:443"
    opened, asked = [], []

    async def port_ok(ip, port):
        opened.append((ip, port))
        return 0.01

    async def answers(_session, origin):
        asked.append(origin)
        shelly.ssl_for(origin)
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_ok)
    monkeypatch.setattr(shelly, "answers", answers)
    steps = await mgr.probe_device(B)
    assert steps["address"] == {"state": "ok", "ip": "192.168.1.11", "moved": False}
    assert opened == [("192.168.1.11", 443)] and asked == ["https://192.168.1.11:443"]
    assert steps["device"] == {"state": "error", "text": shelly.CERT_UNTRUSTED}
    net.devices[B] = ("Hall", "192.168.1.31", "1.5.0", "1.5.0")
    steps = await mgr.probe_device(B)
    assert steps["address"]["moved"] is True and opened[-1] == ("192.168.1.31", 80)
    assert asked[-1] == "http://192.168.1.31"


async def test_report_names_the_certificate_state_only(mgr, net, monkeypatch):
    """The text for a bug ticket names the certificate state of an HTTPS device, never its
    fingerprint; an http device has no certificate line."""
    net.https[B] = bytes(range(32))
    await mgr.scan()

    async def ha_version():
        return "2026.11.2"

    monkeypatch.setattr(mgr, "ha_version", ha_version)
    text = await mgr.device_report(B, "3.14.0")
    assert "HTTPS certificate: untrusted" in text and bytes(range(32)).hex() not in text and "00:01:02" not in text
    assert "HTTPS certificate" not in await mgr.device_report(A, "3.14.0")


async def test_probe_over_http(client, mgr, monkeypatch):
    """POST /api/devices/{id}/probe answers with the steps."""
    await mgr.scan()

    async def port_ok(_ip, _port):
        return 0.01

    async def answers(_session, _origin):
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_ok)
    monkeypatch.setattr(shelly, "answers", answers)
    answer = await client.post(f"/api/devices/{A}/probe", json={}, headers={"X-CSRF-Token": client.csrf})
    assert answer.status == 200 and (await answer.json())["device"]["state"] == "ok"


# ---------------------------------------------------------------- Text for a bug ticket


def test_masking():
    """Names, IPv4 (first two numbers kept), IPv6 and MAC addresses are masked."""
    masker = diagnostics.Masker(["Kitchen light", "shellyplus1-a8032ab12345"])
    text = masker.text(
        "Kitchen light at 192.168.1.10 (fe80::1:2:3) MAC A8:03:2A:B1:23:45 host shellyplus1-a8032ab12345.local 20:14"
    )
    assert "Kitchen" not in text and "192.168.x.x" in text and "[IPv6]" in text
    assert "****2345" in text and "a8032ab12345" not in text and "20:14" in text
    assert text.count("[Name 1]") == 2


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("at fd12::5 now", "at [IPv6] now"),
        ("fd00::abcd", "[IPv6]"),
        ("fd12:3456::1:2", "[IPv6]"),
        ("fd12:3456:789a::1", "[IPv6]"),
        ("fd12:3456:789a:1:2:3:4:5", "[IPv6]"),
        ("url http://[fd12::5]:8098/x", "url http://[IPv6]:8098/x"),
        ("::ffff:192.168.1.10", "[IPv6]"),
        ("reached fd12::5.", "reached [IPv6]."),
        ("address fd12::5: refused", "address [IPv6]: refused"),
        ("at 20:14:05 and 20:14", "at 20:14:05 and 20:14"),
        ("Error: abc:def", "Error: abc:def"),
    ],
)
def test_masking_of_ipv6_forms(raw, masked):
    """Every form of an IPv6 address, also shortened with "::", is masked; times stay."""
    assert diagnostics.Masker([]).text(raw) == masked


async def test_report_of_a_device(mgr, net, monkeypatch):
    """Versions, device, status, masked log lines of this device only; no password."""
    net.unreachable.add(A)
    await mgr.scan()
    mgr.credentials.store(A, mgr.credentials.candidate(2, "shellyplus1-a", "secret-pw"))

    async def ha_version():
        return "2026.11.2"

    monkeypatch.setattr(mgr, "ha_version", ha_version)
    text = await mgr.device_report(A, "3.12.0")
    assert "App: Firmware Manager for Shelly 3.12.0" in text and "Home Assistant: 2026.11.2" in text
    assert "Kitchen" not in text and "192.168.1.10" not in text and "192.168.x.x" in text
    assert "secret-pw" not in text and "Log (last" in text
    assert "Hall" not in text  # other devices stay out
    mgr.connection_test = {"ok": False, "at": 1, "url": URL, "error": "No connection", "detail": "Device reports: -104 x"}
    text = await mgr.device_report(A, "3.12.0")
    assert "connection test: not reachable" in text and "device answer: Device reports: -104 x" in text


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("Download base URL: http://ha.lan:8098 ·", "Download base URL: http://[Host name]:8098 ·"),
        ("fetched from HA.LAN. Done", "fetched from [Host name]. Done"),
        ("other names stay: ha.lan.example, myha.lan, ha.land", "other names stay: ha.lan.example, myha.lan, ha.land"),
    ],
)
def test_masking_of_the_download_host(raw, masked):
    """The host name of the download base URL is masked as a whole name, in any case; a
    longer name that only contains it stays."""
    assert diagnostics.Masker([], ["ha.lan"]).text(raw) == masked


async def test_report_masks_the_host_name_of_the_download_base(mgr, monkeypatch):
    """The bug ticket text names the download base URL with its host name masked (also in the
    log lines) and without a user name or password of a refused address; an IP address of
    the URL keeps the IPv4 rule."""
    m = mgr
    await m.scan()
    m.download_base = "http://admin:s3cret@HomeServer.lan:8098"  # as stored in a settings file changed by hand

    async def ha_version():
        return "2026.11.2"

    monkeypatch.setattr(m, "ha_version", ha_version)
    m.events.add("install", device=m.devices[A]["name"], ok=False, error="No answer from homeserver.lan")
    text = await m.device_report(A, "3.15.0")
    assert "Download base URL: http://***@[Host name]:8098 ·" in text
    assert "homeserver" not in text.lower() and "s3cret" not in text and "admin" not in text
    m.download_base = "http://192.168.1.20:8098"
    assert "Download base URL: http://192.168.x.x:8098 ·" in await m.device_report(A, "3.15.0")


async def test_report_over_http(client, mgr, monkeypatch):
    """GET /api/devices/{id}/report answers with the text."""
    await mgr.scan()

    async def ha_version():
        return None

    monkeypatch.setattr(mgr, "ha_version", ha_version)
    answer = await client.get(f"/api/devices/{A}/report")
    assert answer.status == 200 and "Home Assistant: unknown" in (await answer.json())["text"]


# ---------------------------------------------------------------- Getting started


async def test_getting_started_on_a_fresh_installation_only(net, client, mgr):
    """A fresh installation shows the card until it is hidden; a restart keeps that."""
    fresh = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert fresh.public_state()["getting_started"] is True
    fresh.hide_getting_started()
    assert manager.Manager(dict(OPTIONS), session=None, token="t").getting_started is False
    mgr.getting_started = True
    answer = await client.post("/api/getting-started/hide", json={}, headers={"X-CSRF-Token": client.csrf})
    assert answer.status == 200 and mgr.getting_started is False


async def test_an_existing_installation_gets_no_card(mgr):
    """A state file of an older version (without the field): no card."""
    mgr.save()
    state = json.loads(data_paths.STATE_FILE.read_text())
    del state["getting_started"]
    data_paths.STATE_FILE.write_text(json.dumps(state))
    assert manager.Manager(dict(OPTIONS), session=None, token="t").getting_started is False


# ---------------------------------------------------------------- Areas of Home Assistant


async def test_areas_of_home_assistant(mgr, net):
    """The area name per device; without area None; a failed area request keeps them."""
    net.areas = {"kitchen": "Küche", "garage": "Garage"}
    net.device_areas = {A: "kitchen", B: "garage"}
    await mgr.scan()
    assert (mgr.devices[A]["area"], mgr.devices[B]["area"], mgr.devices[C]["area"]) == ("Küche", "Garage", None)
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == A)["area"] == "Küche"
    net.area_error = ShellyError("no answer")
    await mgr.scan()
    assert mgr.devices[A]["area"] == "Küche"
    net.area_error = None
    net.device_areas = {A: "garage"}
    await mgr.check_device(A)
    assert mgr.devices[A]["area"] == "Garage"


def test_schedule_areas_are_validated():
    """{"areas": [...]}: at least one, no control characters, duplicates dropped."""
    base = {"name": "Nightly", "action": "restart", "time": "03:00", "repeat": {"kind": "daily"}}
    clean = timetable.validate({**base, "devices": {"areas": ["Garage", "", "Garage"]}}, set())
    assert clean["devices"] == {"areas": ["Garage", ""]}
    for bad in ({"areas": []}, {"areas": ["x\n"]}, {"areas": [1]}, {"areas": ["x" * 65]}, {"x": 1}):
        with pytest.raises(ValueError):
            timetable.validate({**base, "devices": bad}, set())
    assert timetable.devices_text({"areas": ["Garage", ""]}, {}) == "Areas: Garage, Without area"
    areas = {A: "Garage", B: None, C: "Küche"}
    assert timetable.chosen_devices({"areas": ["Garage", ""]}, areas) == [A, B]
    assert timetable.chosen_devices("all", areas) == [A, B, C]


async def test_a_schedule_by_area_takes_new_devices(mgr, net):
    """A schedule by area acts on the devices in the area at the time of the run."""
    net.areas = {"garage": "Garage"}
    net.device_areas = {A: "garage"}
    await mgr.scan()
    data = {"name": "Garage", "action": "backup", "time": "03:00", "repeat": {"kind": "daily"},
            "devices": {"areas": ["Garage"]}}
    mgr.create_schedule(data, "alice")
    view = mgr.schedules_view()[0]
    assert view["count"] == 1 and view["devices_text"] == "Areas: Garage"
    net.device_areas[B] = "garage"
    await mgr.scan()
    assert mgr.schedules_view()[0]["count"] == 2
