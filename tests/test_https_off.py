"""Shellys that no longer answer over HTTPS: a pinned one at a new IP is asked over HTTPS
with the pin only, HTTPS switched off on the device (refused port 443, the same device on
plain HTTP; pinned or not) is marked https_off, and "Back to HTTP" is the user's deliberate
decision."""

import asyncio
import ssl
from types import SimpleNamespace

import aiohttp
import device_tls
import manager_checks
import manager_core
import pytest
import shelly
from conftest import B, refused

CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))
HALL_HTTPS = "https://192.168.1.11:443"


def hdr(c):
    """Headers of a valid write request."""
    return {"X-CSRF-Token": c.csrf}


async def wait_idle(mgr):
    """Wait until background checks finished."""
    for _ in range(200):
        if not mgr.checking and not mgr.device_checks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("check did not finish")


async def trusted_hall(mgr, net):
    """Hall (B) reached over HTTPS with its trusted certificate; the recorded requests start empty."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)
    assert mgr.devices[B]["status"] == manager_core.STATUS_CURRENT
    net.asked.clear()
    return mgr.devices[B]


def no_http(net):
    """No device request went to an http origin (plain HTTP only through plain_http_mac)."""
    return not [origin for origin in net.asked if not origin.startswith("https://")]


async def test_pinned_device_at_a_new_ip_is_asked_over_https_only(mgr, net):
    """Home Assistant reports http at a new IP: the pinned device is asked at
    https://<new IP>:443 with its pin, never over http. Refusing HTTPS there while plain
    HTTP answers as another device: the error HTTPS_GONE (no https_off, not "not
    reachable"); a timeout stays "not reachable" and asks nothing over http."""
    hall = await trusted_hall(mgr, net)
    net.devices[B] = ("Hall", "192.168.1.31", "1.5.0", "1.5.0")
    await mgr.check_device(B)
    assert net.asked[0] == "https://192.168.1.31:443" and no_http(net)
    assert hall["origin"] == "https://192.168.1.31:443" and hall["status"] == manager_core.STATUS_CURRENT
    net.devices[B] = ("Hall", "192.168.1.32", "1.5.0", "1.5.0")
    net.https_off.add(B)
    net.http_mac[B] = "001122334455"  # another device answers plain HTTP at that address
    await mgr.check_device(B)
    assert hall["origin"] == "https://192.168.1.32:443" and no_http(net) and net.http_probes == ["192.168.1.32"]
    assert hall["status"] == manager_core.STATUS_ERROR and hall["message"] == shelly.HTTPS_GONE
    assert hall["error_level"] == "error" and hall["unreachable"] is False and "https_off" not in hall
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED
    net.https_off.discard(B)
    net.devices[B] = ("Hall", "192.168.1.33", "1.5.0", "1.5.0")
    net.asleep.add(B)
    await mgr.check_device(B)
    assert hall["origin"] == "https://192.168.1.33:443" and hall["unreachable"] is True
    assert net.http_probes == ["192.168.1.32"] and no_http(net)


async def test_https_switched_off_on_the_same_ip(mgr, net):
    """Port 443 refuses and the same device (MAC address) answers plain HTTP without a
    redirect: https_off (cert state, Attention, installation blocked, error HTTPS_GONE,
    not "not reachable"); no request with credentials over http. HTTPS answering again
    with the pin clears it."""
    hall = await trusted_hall(mgr, net)
    net.https_off.add(B)
    await mgr.check_device(B)
    assert net.http_probes == ["192.168.1.11"] and no_http(net) and hall["origin"] == HALL_HTTPS
    assert hall["https_off"]["at"] > 0 and hall["message"] == shelly.HTTPS_GONE
    assert hall["status"] == manager_core.STATUS_ERROR and hall["error_level"] == "error" and not hall["unreachable"]
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF and manager_core.needs_review(hall)
    assert manager_core.section_of(hall) == manager_core.SECTION_ATTENTION
    hall.update(status=manager_core.STATUS_READY, file="f.zip")
    assert mgr.install_blocker(B) == manager_core.BLOCK_CERTIFICATE
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == B)
    assert view["cert"]["state"] == "https_off" and "https_off" not in view
    net.https_off.discard(B)
    await mgr.check_device(B)
    assert "https_off" not in hall and hall["status"] == manager_core.STATUS_CURRENT
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED


async def test_no_https_off_without_the_evidence(mgr, net):
    """A timeout never asks over http; another MAC address over plain HTTP at the same IP
    is no evidence (the refusal stays "not reachable"); a battery device that times out
    stays asleep. Another certificate on port 443 is the "changed" review and clears
    https_off."""
    hall = await trusted_hall(mgr, net)
    net.asleep.add(B)
    await mgr.check_device(B)
    assert not net.http_probes and hall["unreachable"] is True and "https_off" not in hall
    net.asleep.discard(B)
    net.https_off.add(B)
    net.http_mac[B] = "001122334455"
    await mgr.check_device(B)
    assert net.http_probes == ["192.168.1.11"] and "https_off" not in hall
    assert hall["unreachable"] is True and hall["message"] != shelly.HTTPS_GONE
    net.http_mac.clear()
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF
    net.https_off.discard(B)
    net.https[B] = CERT_TWO
    await mgr.check_device(B)
    assert "https_off" not in hall and manager_core.cert_state(hall) == manager_core.CERT_STATE_CHANGED


async def test_unpinned_device_that_switched_https_off_can_go_back_to_http(mgr, net, monkeypatch):
    """A known device switched to its https origin but never trusted (no pin) that switches
    HTTPS off again: the check reads port 443 (refused) and finds the same device over plain HTTP,
    so it is https_off like a pinned one (error HTTPS_GONE, nothing sent with credentials);
    "Back to HTTP" with the tick moves it to http. A timeout on port 443 or another MAC
    address is no evidence (an untrusted device stays untrusted, a device marked https_off
    keeps the marker and is not reachable), HTTPS answering again clears https_off, and the
    certificate is read once per check."""
    await mgr.scan()
    hall = mgr.devices[B]
    assert hall["mac"] and manager_core.cert_state(hall) is None
    net.https[B] = CERT_ONE  # HTTPS switched on: the check moves it to its https origin
    await mgr.check_device(B)
    assert hall["origin"] == HALL_HTTPS and manager_core.cert_state(hall) == manager_core.CERT_STATE_UNTRUSTED
    net.asked.clear()
    net.https_off.add(B)
    net.http_mac[B] = "001122334455"  # another device answers plain HTTP at that address
    await mgr.check_device(B)
    assert net.http_probes == ["192.168.1.11"] and no_http(net) and "https_off" not in hall
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_UNTRUSTED and hall["message"] == shelly.CERT_UNTRUSTED
    net.http_mac.clear()
    real = device_tls.read_certificate

    async def slow(ip, port=443):
        raise TimeoutError()

    monkeypatch.setattr(device_tls, "read_certificate", slow)
    await mgr.check_device(B)
    assert net.http_probes == ["192.168.1.11"] and "https_off" not in hall
    monkeypatch.setattr(device_tls, "read_certificate", real)
    await mgr.check_device(B)
    assert hall["https_off"]["at"] > 0 and hall["message"] == shelly.HTTPS_GONE and hall["origin"] == HALL_HTTPS
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF and no_http(net)
    assert hall["status"] == manager_core.STATUS_ERROR and not hall["unreachable"]
    assert manager_core.needs_review(hall) and manager_core.section_of(hall) == manager_core.SECTION_ATTENTION
    monkeypatch.setattr(device_tls, "read_certificate", slow)
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF and hall["unreachable"] is True
    monkeypatch.setattr(device_tls, "read_certificate", real)
    net.http_mac[B] = "001122334455"
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF and hall["unreachable"] is True
    net.http_mac.clear()
    net.https_off.discard(B)
    reads = net.certificate_reads
    await mgr.check_device(B)
    assert "https_off" not in hall and manager_core.cert_state(hall) == manager_core.CERT_STATE_UNTRUSTED
    assert net.certificate_reads == reads + 1 and hall["tls_seen"]["sha256"] == CERT_ONE.hex()  # read once
    assert hall["message"] == shelly.CERT_UNTRUSTED
    net.https_off.add(B)
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF
    await mgr.back_to_http(B, acknowledged=True, user="u")
    assert hall["origin"] == "http://192.168.1.11:80" and "https_off" not in hall and "tls" not in hall
    await mgr.check_device(B)
    assert hall["status"] == manager_core.STATUS_CURRENT and manager_core.cert_state(hall) is None


def test_https_refused_counts_refusals_and_handshakes_only():
    """Refused connection and failed TLS handshake count; timeouts and other errors never."""
    assert manager_core.https_refused(refused("192.168.1.11"))
    assert not manager_core.https_refused(TimeoutError())
    assert not manager_core.https_refused(OSError("no route"))
    assert not manager_core.https_refused(shelly.CertificateChangedError(shelly.CERT_CHANGED))


async def test_trust_is_refused_while_https_is_off(mgr, net):
    """A device that switched HTTPS off is not trusted on its own and skipped by "Trust all"."""
    await trusted_hall(mgr, net)
    net.https_off.add(B)
    await mgr.check_device(B)
    with pytest.raises(shelly.ShellyError, match="switched off"):
        await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    results = await mgr.trust_certificates([{"id": B, "sha256": CERT_ONE.hex()}], user="u")
    assert results[0]["result"] == "skipped" and results[0]["message"] == manager_checks.CERT_SKIP_HTTPS_OFF


async def test_back_to_http_is_a_confirmed_decision(client, mgr, net):
    """POST /api/devices/{id}/certificate/http: CSRF, confirm and acknowledged required;
    only for https_off; the evidence is taken again (409 if HTTPS answers or plain HTTP
    answers as another device); refused while work runs. Then http origin, pin and marker
    dropped, logged, and the device is checked over http in the background."""
    hall = await trusted_hall(mgr, net)
    url = f"/api/devices/{B}/certificate/http"
    body = {"confirm": True, "acknowledged": True}
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 400 and await r.text() == manager_checks.HTTP_NOT_OFF
    net.https_off.add(B)
    await mgr.check_device(B)
    assert (await client.post(url, json=body)).status == 403
    for wrong in ({"confirm": True}, {"acknowledged": True}, {"confirm": True, "acknowledged": "yes"}):
        r = await client.post(url, json=wrong, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete"
    net.https_off.discard(B)  # HTTPS answers again: the certificate can be read
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.HTTPS_AGAIN
    net.https_off.add(B)
    net.http_mac[B] = "001122334455"
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.HTTP_NOT_SAME
    net.http_mac.clear()
    mgr.reloading.add(B)
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_core.BLOCKER_TEXTS["reloading"]
    mgr.reloading.discard(B)
    assert hall["origin"] == HALL_HTTPS and "tls" in hall and no_http(net)
    r = await client.post(url, json=body, headers={**hdr(client), "X-Remote-User-Name": "alice"})
    assert r.status == 200 and await r.json() == {"http": True}
    assert hall["origin"].startswith("http://192.168.1.11") and not {"tls", "tls_seen", "https_off"} & set(hall)
    assert device_tls.pin_for(HALL_HTTPS) is None
    entry = next(e for e in reversed(mgr.events.entries) if e["kind"] == "device")
    assert entry["action"] == "back_to_http" and entry["device"] == "Hall" and entry["user"] == "alice"
    await wait_idle(mgr)
    assert hall["status"] == manager_core.STATUS_CURRENT and manager_core.cert_state(hall) is None
    assert net.asked[-1].startswith("http://192.168.1.11")


async def test_probe_of_a_moved_pinned_device_uses_https_with_its_pin(mgr, net, monkeypatch):
    """"Try again" for a pinned device at a new IP: port 443 of the new IP is tested and the
    answer asked there with the device's pin (the new origin has no registered pin yet)."""
    await trusted_hall(mgr, net)
    opened, asked = [], []

    async def port_ok(ip, port):
        opened.append((ip, port))
        return 0.01

    async def answers(_session, origin, pin=None):
        asked.append((origin, pin))
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_ok)
    monkeypatch.setattr(shelly, "answers", answers)
    net.devices[B] = ("Hall", "192.168.1.31", "1.5.0", "1.5.0")
    steps = await mgr.probe_device(B)
    assert steps["address"]["moved"] is True and opened == [("192.168.1.31", 443)]
    assert asked == [("https://192.168.1.31:443", CERT_ONE)] and steps["device"]["state"] == "ok"


@pytest.mark.parametrize("value, valid", [
    ({"at": 1764500000}, True),
    ({"at": True}, False),
    ({"at": -1}, False),
    ({"at": 1, "ip": "192.168.1.11"}, False),
    ("yes", False),
])
def test_https_off_shape(value, valid):
    """The stored marker: only the time HTTPS was found switched off."""
    assert manager_core.valid_https_off(value) is valid


async def test_https_gone_stays_at_the_new_ip_until_https_answers(mgr, net):
    """The error HTTPS_GONE of a pinned device at a new IP stays for later checks at that
    IP (marker new_ip), a timeout in between included; HTTPS answering there with the pin
    clears it, and a refusal after that is "not reachable" again."""
    hall = await trusted_hall(mgr, net)
    net.devices[B] = ("Hall", "192.168.1.32", "1.5.0", "1.5.0")
    net.https_off.add(B)
    net.http_mac[B] = "001122334455"  # no evidence of HTTPS switched off
    await mgr.check_device(B)
    assert hall["message"] == shelly.HTTPS_GONE and hall["new_ip"]["at"] > 0
    await mgr.check_device(B)  # same IP now
    assert hall["origin"] == "https://192.168.1.32:443" and hall["message"] == shelly.HTTPS_GONE
    assert hall["unreachable"] is False and no_http(net)
    net.https_off.discard(B)
    net.asleep.add(B)
    await mgr.check_device(B)
    assert hall["unreachable"] is True and "new_ip" in hall
    net.asleep.discard(B)
    net.https_off.add(B)
    await mgr.check_device(B)
    assert hall["message"] == shelly.HTTPS_GONE
    net.https_off.discard(B)
    await mgr.check_device(B)
    assert hall["status"] == manager_core.STATUS_CURRENT and "new_ip" not in hall
    net.https_off.add(B)
    await mgr.check_device(B)
    assert hall["unreachable"] is True and hall["message"] != shelly.HTTPS_GONE


@pytest.mark.parametrize("answer", ["ÄÖ0011223344", "aabbcc00000b ", "", "AA:BB:CC:00:00:0B"])
async def test_an_odd_mac_over_http_is_another_device(client, mgr, net, answer):
    """A MAC address over plain HTTP that is not exactly the device's (non-ASCII, blanks,
    separators, empty) is no evidence: no unexpected error, "Back to HTTP" refused with 409."""
    hall = await trusted_hall(mgr, net)
    net.https_off.add(B)
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_HTTPS_OFF
    net.http_mac[B] = answer
    r = await client.post(f"/api/devices/{B}/certificate/http", json={"confirm": True, "acknowledged": True},
                          headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.HTTP_NOT_SAME and "tls" in hall
    await mgr.check_device(B)
    assert not hall["message"].startswith("Unexpected error")


async def test_back_to_http_refused_when_a_check_ended_meanwhile(mgr, net, monkeypatch):
    """A check that ends while "Back to HTTP" takes the evidence and changes the origin or
    the state (no longer https_off): refused, nothing changed."""
    hall = await trusted_hall(mgr, net)
    net.https_off.add(B)
    await mgr.check_device(B)
    probe, changes = shelly.plain_http_mac, [lambda d: d.pop("https_off"), lambda d: d.update(origin="https://192.168.1.40:443")]

    async def checked_meanwhile(session, ip):
        """The same device over HTTP, while a check changed the device."""
        changes.pop(0)(hall)
        return await probe(session, ip)

    monkeypatch.setattr(shelly, "plain_http_mac", checked_meanwhile)
    for _ in range(2):
        with pytest.raises(shelly.ShellyError, match="checked meanwhile"):
            await mgr.back_to_http(B, acknowledged=True, user="u")
        assert hall["origin"].startswith("https://") and "tls" in hall
        hall.update(origin=HALL_HTTPS, https_off={"at": 1})


def test_https_refused_by_the_ssl_errors_of_aiohttp():
    """A failed TLS handshake (ClientConnectorSSLError) counts; a certificate aiohttp
    itself refuses (ClientConnectorCertificateError) never does."""
    key = SimpleNamespace(host="192.168.1.11", port=443, ssl=True)
    handshake = aiohttp.ClientConnectorSSLError(key, ssl.SSLError(1, "handshake failure"))
    assert manager_core.https_refused(handshake)
    certificate = aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError("bad certificate"))
    assert not manager_core.https_refused(certificate)
