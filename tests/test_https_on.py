"""HTTPS on at a Shelly the app reaches over http: at every check of such a device (Gen2 or
later, firmware 2.0.0 or later, no battery device) port 443 at its IP gets one TLS handshake
(nothing sent, at most HTTPS_ON_WAIT_S); a completed one sets the marker https_on, a refusal
or a failed handshake drops it, a timeout keeps it. The marker lives in state.json only; the
UI gets the flag https_unused. "Back to HTTP", the removal of the app's certificate that
ends over plain HTTP and a set-up or replace that pins the new certificate drop the marker.

The certificate jobs use the FakeNet Shellys of conftest.shelly_certs."""

import asyncio
import json
import ssl

import data_paths
import device_tls
import manager
import manager_checks
import manager_core
import manager_installs
import pytest
from conftest import OPTIONS, A, B
from test_device_cert import capable, run, trusted_hall

CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))
KITCHEN_IP = "192.168.1.10"
MARKER = {"at": 1, "sha256": CERT_ONE.hex()}  # a valid https_on marker, set by hand before the action under test


class Port443:
    """Fake device_tls.read_certificate for Kitchen (A): what port 443 does ("on": presents
    cert, "refused", "handshake": no TLS handshake, "slow": never answers) and the reads."""

    def __init__(self, monkeypatch):
        self.mode = "on"
        self.cert = CERT_ONE
        self.reads = []
        monkeypatch.setattr(device_tls, "read_certificate", self.read)
        monkeypatch.setattr(manager_checks, "HTTPS_ON_WAIT_S", 0.05)

    async def read(self, ip, port=443):
        self.reads.append((ip, port))
        if self.mode == "refused":
            raise ConnectionRefusedError(111, "Connect call failed")
        if self.mode == "handshake":
            raise ssl.SSLError("wrong version number")
        if self.mode == "slow":
            await asyncio.sleep(10)
        return device_tls.CertificateInfo(self.cert, "CN=shelly", "2025-01-01", "2035-01-01")


def view_of(mgr, device_id):
    """The public state of one device."""
    return next(d for d in mgr.public_state()["devices"] if d["id"] == device_id)


@pytest.fixture
def port443(monkeypatch):
    """Port 443 of Kitchen (A), see Port443."""
    return Port443(monkeypatch)


async def capable_kitchen(mgr, net):
    """Kitchen (A) on firmware 2.0.0, reached over http, checked once."""
    name, ip, _version, _offer = net.devices[A]
    net.devices[A] = (name, ip, "2.0.0", "2.0.0")
    await mgr.scan()
    return mgr.devices[A]


async def test_https_on_is_set_dropped_and_kept(mgr, net, port443):
    """A completed handshake sets https_on {at, sha256}; a timeout keeps it as stored; a
    refused connection or a failed handshake drops it. Only the device IP, port 443."""
    kitchen = await capable_kitchen(mgr, net)
    assert port443.reads == [(KITCHEN_IP, 443)]
    assert kitchen["origin"].startswith("http://") and kitchen["https_on"]["sha256"] == CERT_ONE.hex()
    assert manager_core.valid_https_on(kitchen["https_on"])
    stored = dict(kitchen["https_on"])
    port443.mode = "slow"
    await mgr.check_device(A)
    assert kitchen["https_on"] == stored and kitchen["status"] == manager_core.STATUS_CURRENT
    port443.mode = "refused"
    await mgr.check_device(A)
    assert "https_on" not in kitchen
    port443.mode, port443.cert = "on", CERT_TWO
    await mgr.check_device(A)
    assert kitchen["https_on"]["sha256"] == CERT_TWO.hex()
    port443.mode = "handshake"
    await mgr.check_device(A)
    assert "https_on" not in kitchen
    assert set(port443.reads) == {(KITCHEN_IP, 443)}


async def test_no_probe_for_old_firmware_battery_or_gen1(mgr, net, port443):
    """Firmware below 2.0.0, a battery device and a Gen1 device get no handshake and lose
    a stored marker."""
    await mgr.scan()
    assert not port443.reads and "https_on" not in mgr.devices[A]  # 1.4.0
    kitchen = await capable_kitchen(mgr, net)
    assert "https_on" in kitchen
    port443.reads.clear()
    net.battery.add(A)
    await mgr.check_device(A)
    assert kitchen["battery"] is True and not port443.reads and "https_on" not in kitchen
    gen1 = {"name": "G1", "origin": f"http://{KITCHEN_IP}", "gen": 1, "version": "2.0.0",
            "https_on": {"at": 1, "sha256": CERT_ONE.hex()}}
    await mgr._probe_https_on(gen1)
    assert not port443.reads and "https_on" not in gen1


async def test_https_origin_clears_and_skips(mgr, net, port443):
    """A device at an https origin gets no handshake and loses the marker (switch to HTTPS
    by the redirect included); https_unused stays False for it."""
    kitchen = await capable_kitchen(mgr, net)
    assert view_of(mgr, A)["https_unused"] is True
    port443.reads.clear()
    pinned = {"name": "P", "origin": f"https://{KITCHEN_IP}:443", "gen": 2, "version": "2.0.0",
              "https_on": {"at": 1, "sha256": CERT_ONE.hex()}}
    await mgr._probe_https_on(pinned)
    assert not port443.reads and "https_on" not in pinned
    net.https[A] = CERT_ONE  # plain HTTP now redirects to HTTPS
    await mgr.check_device(A)
    assert kitchen["origin"] == f"https://{KITCHEN_IP}:443" and "https_on" not in kitchen
    assert view_of(mgr, A)["https_unused"] is False


async def test_moved_device_loses_the_marker(mgr, net, port443):
    """At a new IP the marker of the former one is dropped; a timeout there sets nothing."""
    kitchen = await capable_kitchen(mgr, net)
    assert "https_on" in kitchen
    port443.mode = "slow"
    net.devices[A] = ("Kitchen", "192.168.1.30", "2.0.0", "2.0.0")
    await mgr.check_device(A)
    assert kitchen["origin"] == "http://192.168.1.30" and "https_on" not in kitchen
    assert port443.reads[-1] == ("192.168.1.30", 443)


async def test_public_state_has_the_flag_only(mgr, net, port443):
    """public_state names https_unused (http origin and a valid marker) but never the
    marker itself; a damaged marker counts as none."""
    kitchen = await capable_kitchen(mgr, net)
    view = view_of(mgr, A)
    assert view["https_unused"] is True and "https_on" not in view
    assert view["cert"] is None and view_of(mgr, B)["https_unused"] is False
    assert CERT_ONE.hex() not in json.dumps(mgr.public_state())
    kitchen["https_on"] = {"at": 1, "sha256": "xyz"}
    assert view_of(mgr, A)["https_unused"] is False


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ({"at": 5, "sha256": "ab" * 32}, True),
        ({"at": 0, "sha256": "0f" * 32}, True),
        ({"at": 5}, False),
        ({"at": -1, "sha256": "ab" * 32}, False),
        ({"at": True, "sha256": "ab" * 32}, False),
        ({"at": "5", "sha256": "ab" * 32}, False),
        ({"at": 5, "sha256": "AB" * 32}, False),
        ({"at": 5, "sha256": "ab" * 31}, False),
        ({"at": 5, "sha256": "ab" * 32, "x": 1}, False),
        ("yes", False),
        (None, False),
    ],
)
def test_https_on_shape(value, valid):
    """valid_https_on: exactly {at: seconds >= 0, sha256: 64 lower-case hex}."""
    assert manager_core.valid_https_on(value) is valid


def test_damaged_marker_is_dropped_at_the_start(net, caplog):
    """A damaged https_on in state.json is dropped at the start with a warning; a valid one stays."""
    good = {"at": 5, "sha256": "ab" * 32}
    devices = {
        A: {"name": "K", "origin": f"http://{KITCHEN_IP}", "https_on": good},
        B: {"name": "H", "origin": "http://192.168.1.11", "https_on": {"at": 5, "sha256": "nope"}},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices}))
    with caplog.at_level("WARNING", logger="sfm.manager"):
        m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["https_on"] == good and "https_on" not in m.devices[B]
    assert sum("damaged certificate data (https_on)" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("kind", [manager_installs.CERT_SETUP, manager_installs.CERT_REPLACE])
async def test_certificate_setup_or_replace_drops_the_marker(mgr, net, shelly_certs, kind):
    """Certificate set-up (Kitchen over http) or replace (Hall over its pinned https origin):
    the job that pins the new certificate drops https_on; https_unused stays False."""
    if kind == manager_installs.CERT_SETUP:
        await capable(mgr, net, A)
        device_id = A
    else:
        await trusted_hall(mgr, net)
        device_id = B
    dev = mgr.devices[device_id]
    dev["https_on"] = dict(MARKER)
    job = await run(mgr, device_id, kind)
    assert job["ok"] is True and dev["origin"].startswith("https://") and dev["tls"]["created"] is True
    assert "https_on" not in dev and view_of(mgr, device_id)["https_unused"] is False


async def test_back_to_http_drops_the_marker(mgr, net):
    """"Back to HTTP" for a device that switched HTTPS off drops https_on together with the
    pin; at the http origin the device shows no https_unused until a check sets it anew."""
    hall = await trusted_hall(mgr, net)
    net.https_off.add(B)
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF
    hall["https_on"] = dict(MARKER)
    await mgr.back_to_http(B, acknowledged=True, user="u")
    assert hall["origin"] == "http://192.168.1.11:80" and "tls" not in hall and "https_on" not in hall
    assert view_of(mgr, B)["https_unused"] is False


async def test_removal_back_to_http_drops_the_marker(mgr, net, shelly_certs):
    """Removal of the certificate that ends over plain HTTP (straight back to http, like
    "Back to HTTP") drops https_on with the pin."""
    hall = await trusted_hall(mgr, net)
    hall["https_on"] = dict(MARKER)
    net.boot[B] = "http"
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["ok"] is True and job["after"] == "http" and hall["origin"] == "http://192.168.1.11:80"
    assert "tls" not in hall and "https_on" not in hall and view_of(mgr, B)["https_unused"] is False
