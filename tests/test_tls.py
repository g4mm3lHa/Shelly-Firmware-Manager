"""Certificate pinning and TLS error texts against a real local HTTPS server.

A self-signed certificate (made with openssl per test session) plays the in-house
certificate of a Shelly server: a pinned fingerprint accepts it, any other is
refused, an unpinned request fails the normal validation, and the error texts name
the fingerprint the server presented (read with a separate connection that sends
nothing). Requests for *.shelly.cloud are resolved to 127.0.0.1. The certificate
fixture lives in conftest.py.

Device certificates (device_tls): the pin registry (one FingerprintSet instance per
origin, set_pins replaces the whole map), the certificate reader against the same
server, and the DER reader on a real openssl certificate and on truncated, damaged and
hand-built input (fields None where unreadable, never an exception)."""

import datetime
import hashlib
import random
import socket

import aiohttp
import device_tls
import pytest
import shelly
import shelly_cloud
import tls
from aiohttp import web
from aiohttp.abc import AbstractResolver

OTHER = "AB:" * 31 + "AB"  # a fingerprint of no certificate here


@pytest.fixture
async def https(certificate):
    """Port of a local HTTPS server that answers every GET with "changelog"."""
    context = certificate.server_context()

    async def page(_request):
        return web.Response(text="changelog")

    app = web.Application()
    app.router.add_get("/{tail:.*}", page)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock, ssl_context=context).start()
    yield sock.getsockname()[1]
    await runner.cleanup()


class LocalResolver(AbstractResolver):
    """Resolves every host name to 127.0.0.1 (the local HTTPS server)."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": socket.AI_NUMERICHOST}]

    async def close(self):
        return None


@pytest.fixture
async def session():
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=LocalResolver())) as s:
        yield s


@pytest.fixture
def test_port(https, monkeypatch):
    """The local test server listens on a free port; the manufacturer rule allows only the
    default port of the scheme, so that port stands in for 443 here."""
    monkeypatch.setitem(shelly_cloud.DEFAULT_PORTS, "https", https)
    return https


def pins(*fingerprints):
    return tls.CertificatePins([{"host": "updates.shelly.cloud", "sha256": f} for f in fingerprints])


async def test_pinned_certificate_is_accepted(test_port, certificate, session):
    """The stored fingerprint accepts the in-house certificate, also as one of
    several entries of the host."""
    url = f"https://updates.shelly.cloud:{test_port}/changelog"
    fingerprint = certificate[2]
    assert await shelly_cloud.fetch_cloud_text(session, url, pins(fingerprint), 1024) == "changelog"
    assert await shelly_cloud.fetch_cloud_text(session, url, pins(OTHER, fingerprint), 1024) == "changelog"


async def test_other_certificate_is_refused_with_its_fingerprint(test_port, certificate, session):
    """A certificate that matches none of the stored fingerprints is refused; the
    message names the presented one."""
    url = f"https://updates.shelly.cloud:{test_port}/changelog"
    with pytest.raises(shelly.ShellyError, match="matches NONE of the stored fingerprints") as err:
        await shelly_cloud.fetch_cloud_text(session, url, pins(OTHER), 1024)
    assert f"Presented: {certificate[2]}." in str(err.value)


async def test_unpinned_certificate_fails_the_normal_validation(https, certificate):
    """Without a pin the certificate is validated against the public authorities and
    refused; the explanation reads the presented fingerprint without sending data."""
    url = f"https://127.0.0.1:{https}/changelog"
    async with aiohttp.ClientSession() as plain:
        with pytest.raises(aiohttp.ClientConnectorCertificateError) as err:
            await plain.get(url, ssl=tls.CertificatePins([]).ssl_for(url))
    text = await tls.explain_tls_error(url, err.value)
    assert text.startswith("Certificate of 127.0.0.1 is not publicly trusted.")
    assert f"SHA-256: {certificate[2]}." in text and '"pinned_certificates"' in text
    assert await tls.peer_fingerprint("127.0.0.1", https) == certificate[2]


async def test_explanation_when_the_certificate_cannot_be_read():
    """A server that is gone: the explanation says the fingerprint is not readable."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens there any more
    text = await tls.explain_tls_error(f"https://127.0.0.1:{port}/", OSError("certificate verify failed"))
    assert "SHA-256: not readable (" in text


# ---- Device certificates: pin registry


DIGEST_A, DIGEST_B = bytes(range(32)), bytes(range(1, 33))


def test_registry_hands_out_one_instance_per_origin():
    """The same FingerprintSet for an origin as long as its pin stays (aiohttp pools
    connections by the ssl object's identity); a new pin is a new object."""
    origin = "https://192.168.1.10:443"
    device_tls.set_pins({origin: DIGEST_A})
    first = device_tls.pin_for(origin)
    assert isinstance(first, tls.FingerprintSet) and first.digests == {DIGEST_A}
    assert device_tls.pin_for(origin) is first and device_tls.pin_for(origin + "/") is first
    assert device_tls.pin_for("HTTPS://192.168.1.10:443") is first
    device_tls.set_pins({origin: DIGEST_A, "https://192.168.1.11:443": DIGEST_A})
    assert device_tls.pin_for(origin) is first  # same pin: same instance
    assert device_tls.pin_for("https://192.168.1.11:443") is not first  # one instance per origin
    device_tls.set_pins({origin: DIGEST_B})
    changed = device_tls.pin_for(origin)
    assert changed is not first and changed.digests == {DIGEST_B}


def test_set_pins_replaces_the_whole_map():
    """Origins missing from a new map lose their pin; an empty map clears all; a digest
    of the wrong length is refused and leaves the registry as it was."""
    device_tls.set_pins({"https://192.168.1.10:443": DIGEST_A, "https://192.168.1.11:443": DIGEST_B})
    device_tls.set_pins({"https://192.168.1.11:443": DIGEST_B})
    assert device_tls.pin_for("https://192.168.1.10:443") is None
    kept = device_tls.pin_for("https://192.168.1.11:443")
    with pytest.raises(ValueError, match="32 bytes"):
        device_tls.set_pins({"https://192.168.1.12:443": b"short"})
    assert device_tls.pin_for("https://192.168.1.11:443") is kept
    assert device_tls.pin_for("https://192.168.1.12:443") is None
    device_tls.set_pins({})
    assert device_tls.pin_for("https://192.168.1.11:443") is None
    assert device_tls.pin_for("http://192.168.1.11:80") is None


# ---- Device certificates: reader


def check_dates(info):
    """notBefore is the day the test certificate was made (UTC; openssl may write the
    day before around midnight), notAfter two days later."""
    today = datetime.datetime.now(datetime.UTC).date()
    not_before = datetime.date.fromisoformat(info.not_before)
    assert today - datetime.timedelta(days=1) <= not_before <= today
    assert datetime.date.fromisoformat(info.not_after) == not_before + datetime.timedelta(days=2)


def test_reader_on_a_real_certificate(certificate):
    """Issuer and validity of an openssl certificate; the SHA-256 of its DER form."""
    info = device_tls.certificate_info(certificate.der)
    assert info.sha256 == hashlib.sha256(certificate.der).digest()
    assert info.issuer == "CN=updates.shelly.cloud, O=Test devices"
    check_dates(info)


async def test_read_certificate_from_a_server(https, certificate):
    """read_certificate reads what the server presents (unverified, nothing sent);
    only IP addresses are accepted; a closed port is an OSError."""
    info = await device_tls.read_certificate("127.0.0.1", https)
    assert info == device_tls.certificate_info(certificate.der)
    with pytest.raises(ValueError):
        await device_tls.read_certificate("localhost", https)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(OSError):
        await device_tls.read_certificate("127.0.0.1", port)


def test_reader_never_raises_on_damaged_input(certificate):
    """Every truncation gives None fields (the outer length no longer fits); flipped
    bytes, random bytes and oversized input never raise."""
    der = certificate.der
    for end in range(len(der)):
        info = device_tls.certificate_info(der[:end])
        assert (info.issuer, info.not_before, info.not_after) == (None, None, None)
        assert info.sha256 == hashlib.sha256(der[:end]).digest()
    generator = random.Random(7)
    for pos in range(len(der)):
        damaged = bytearray(der)
        damaged[pos] ^= 1 << generator.randrange(8)
        device_tls.certificate_info(bytes(damaged))
    for _ in range(300):
        device_tls.certificate_info(bytes(generator.randrange(256) for _ in range(generator.randrange(64))))
    too_large = der + bytes(device_tls.MAX_DER)
    assert device_tls.certificate_info(too_large).issuer is None
    for garbage in (b"", b"\x30", b"\x30\x80\x00\x00", b"\x30\x85" + b"\xff" * 5, b"\x1f\x01\x00",
                    b"\x30\x84\xff\xff\xff\xff", b"\x30\x00", b"not a certificate"):
        assert device_tls.certificate_info(garbage) == device_tls.CertificateInfo(
            hashlib.sha256(garbage).digest(), None, None, None)


def element(tag, content):
    """One DER element (short or long length form)."""
    length = len(content)
    if length < 0x80:
        return bytes([tag, length]) + content
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(raw)]) + raw + content


def made_certificate(issuer, not_before, not_after, version=True):
    """A minimal certificate: tbsCertificate with [version], serial, algorithm, the given
    issuer Name and validity times (each a DER element)."""
    algorithm = element(0x30, element(0x06, bytes([0x2A, 0x86, 0x48, 0xCE, 0x3D, 0x04, 0x03, 0x02])))
    tbs = (element(0xA0, element(0x02, b"\x02")) if version else b"") + element(0x02, b"\x01") + algorithm
    tbs += element(0x30, issuer) + element(0x30, not_before + not_after) + element(0x30, b"")
    return element(0x30, element(0x30, tbs) + algorithm + element(0x03, b"\x00"))


def name(*attributes):
    """Name elements from (OID bytes, string tag, value bytes)."""
    return b"".join(element(0x31, element(0x30, element(0x06, oid) + element(tag, value)))
                    for oid, tag, value in attributes)


CN, O, OTHER_OID = b"\x55\x04\x03", b"\x55\x04\x0a", b"\x2b\x06\x01\x04\x01\x82\x37\x14"


def test_reader_on_hand_built_certificates():
    """String types (UTF-8, BMP), an unknown attribute as dotted OID, control characters
    dropped, a long issuer clipped; UTCTime years 50-99 are 19xx, else 20xx;
    GeneralizedTime; an impossible date or another time type is None while the other
    fields are still read; no version field."""
    utc = lambda text: element(0x17, text.encode())
    general = lambda text: element(0x18, text.encode())
    issuer = name((CN, 0x0C, "Shelly Gerät\x07".encode()), (O, 0x1E, "Allterco".encode("utf-16-be")),
                  (OTHER_OID, 0x13, b"x"))
    info = device_tls.certificate_info(made_certificate(issuer, utc("491231235959Z"), general("20991231235959Z")))
    assert info.issuer == "CN=Shelly Gerät, O=Allterco, 1.3.6.1.4.1.311.20=x"
    assert (info.not_before, info.not_after) == ("2049-12-31", "2099-12-31")
    info = device_tls.certificate_info(made_certificate(name((CN, 0x13, b"a")), utc("500101000000Z"),
                                                        utc("991301000000Z"), version=False))
    assert (info.issuer, info.not_before, info.not_after) == ("CN=a", "1950-01-01", None)
    info = device_tls.certificate_info(made_certificate(name((CN, 0x04, b"octets")), element(0x02, b"\x01"),
                                                        general("2026")))
    assert (info.issuer, info.not_before, info.not_after) == (None, None, None)
    info = device_tls.certificate_info(made_certificate(name((CN, 0x0C, b"y" * 300)), utc("260101000000Z"),
                                                        utc("270101000000Z")))
    assert info.issuer == "CN=" + "y" * 197 and info.not_after == "2027-01-01"


def test_connection_error_names_the_pin_not_an_object():
    """A failed connection to a pinned origin reads well in the device row and the log."""
    key = aiohttp.client_reqrep.ConnectionKey(
        "192.168.1.10", 443, True, tls.FingerprintSet([bytes(32)]), None, None, None
    )
    text = shelly.error_text(aiohttp.ClientConnectorError(key, OSError(113, "No route to host")))
    assert "ssl:pinned certificate" in text
    assert "object at" not in text
