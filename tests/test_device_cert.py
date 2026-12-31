"""HTTPS certificate the app makes for a Shelly: the key and certificate of device_cert,
the upload in pieces (Shelly.PutHTTPServerCert / Shelly.PutHTTPServerKey) and the removal
over the real transport, and the job of the manager – set up, replace, remove – with its
restart, its comparison, the pin without the trust dialog, its refusals (one job at a time,
busy devices, devices that cannot take one) and that the private key never reaches the log,
the activity log, the state file, the state of the UI or an error.

Device errors come over the real transport (a local test server, shelly._exchange); the
Shellys of the job are FakeNet devices (conftest.shelly_certs)."""

import asyncio
import datetime
import hashlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
import data_paths
import device_cert
import manager_checks
import manager_core
import manager_installs
import pytest
import shelly
from aiohttp import web
from conftest import FACTORY_CERT, A, B, C
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from shelly import ShellyError
from test_device_transport import FakeDevice, rpc_by_method

REAL_DEVICE_INFO = shelly.device_info  # the real one: the net fixture replaces it in every test
REAL_PUT_CERT = shelly.put_server_certificate
REAL_PUT_KEY = shelly.put_server_key
REAL_REMOVE = shelly.remove_server_certificate
CERT_ONE = bytes(range(32))  # SHA-256 of the factory certificate Hall (B) presents in these tests
KITCHEN_HTTP, HALL_HTTPS = "http://192.168.1.10", "https://192.168.1.11:443"


def parsed(made):
    """The certificate of a NewCertificate, read by cryptography."""
    return x509.load_pem_x509_certificate(made.cert_pem.encode())


async def capable(mgr, net, *device_ids):
    """Check the devices with firmware 2.0.0 (they can take a certificate from the app)."""
    for device_id in device_ids:
        name, ip, _version, _offer = net.devices[device_id]
        net.devices[device_id] = (name, ip, "2.0.0", "2.0.0")
    await mgr.scan()


async def trusted_hall(mgr, net):
    """Hall (B) on firmware 2.0.0, reached over HTTPS with its trusted factory certificate."""
    net.https[B] = CERT_ONE
    await capable(mgr, net, A, B)
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)  # firmware read over HTTPS with the pin
    return mgr.devices[B]


async def real_put(session, origin, cert_pem, key_pem, auth):
    """The real upload of a certificate and its key (put_server_certificate, put_server_key)."""
    await REAL_PUT_CERT(session, origin, cert_pem, auth)
    return await REAL_PUT_KEY(session, origin, key_pem, auth)


async def run(mgr, device_id, kind, user="alice"):
    """Reserve and run one certificate job; returns the job."""
    mgr.reserve_certificate(device_id, kind, user)
    await mgr.run_certificate_job()
    return mgr.cert_job


# ---------------------------------------------------------------- Key and certificate (device_cert)


@pytest.mark.parametrize("ip", ["192.168.1.10", "fd00::1:2", "[fd00::1:2]"])
def test_certificate_for_the_ip_of_the_device(ip):
    """A self-signed X.509 v3 certificate for the IP address (SAN, IPv4 and IPv6), CN "Shelly
    <model>", EC P-256 with ECDSA-SHA256, from 5 minutes ago to the same day and time 10 years
    later, the fixed extensions;
    the fingerprint is the SHA-256 of the DER form and the key PEM (PKCS#8) belongs to it."""
    now = datetime.datetime(2026, 12, 12, 10, 0, tzinfo=datetime.UTC)
    made = device_cert.create(ip, "SNSW-001X16EU", now=now)
    cert = parsed(made)
    assert cert.version == x509.Version.v3
    assert cert.subject == cert.issuer
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "Shelly SNSW-001X16EU"
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address(ip.strip("[]"))]
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)
    assert isinstance(cert.public_key().curve, ec.SECP256R1)
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)
    cert.verify_directly_issued_by(cert)  # self-signed: its own key signed it
    assert cert.not_valid_before_utc == now - datetime.timedelta(minutes=5)
    assert cert.not_valid_after_utc == datetime.datetime(2036, 12, 12, 10, 0, tzinfo=datetime.UTC)
    assert (made.not_before, made.not_after) == ("2026-12-12", "2036-12-12")
    basic = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert basic.critical and basic.value.ca is False
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert usage.digital_signature and usage.key_agreement and not usage.key_cert_sign
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert made.sha256 == hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).digest()
    assert made.sha256 == cert.fingerprint(hashes.SHA256())
    assert made.key_pem.startswith("-----BEGIN PRIVATE KEY-----")  # PKCS#8, not encrypted
    key = serialization.load_pem_private_key(made.key_pem.encode(), password=None)
    assert key.public_key() == cert.public_key()


@pytest.mark.parametrize(("now", "after"), [
    (datetime.datetime(2028, 2, 29, 0, 3, tzinfo=datetime.UTC), datetime.datetime(2038, 2, 28, 0, 3)),
    (datetime.datetime(2027, 3, 1, 12, 0, tzinfo=datetime.UTC), datetime.datetime(2037, 3, 1, 12, 0)),
    (datetime.datetime(2026, 12, 31, 23, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))),
     datetime.datetime(2037, 1, 1, 4, 59)),
])
def test_valid_until_the_same_day_ten_years_later(now, after):
    """The validity ends on the same day and time (UTC) 10 years later; 29 February ends on
    28 February; the start is 5 minutes before (also across midnight)."""
    made = device_cert.create("192.168.1.10", now=now)
    cert = parsed(made)
    assert cert.not_valid_after_utc == after.replace(tzinfo=datetime.UTC)
    assert cert.not_valid_before_utc == now.astimezone(datetime.UTC) - device_cert.BACKDATE
    assert made.not_after == after.date().isoformat()
    assert made.not_before == cert.not_valid_before_utc.date().isoformat()


def test_every_certificate_is_new():
    """A new key and a random serial number per call."""
    one, two = device_cert.create("192.168.1.10"), device_cert.create("192.168.1.10")
    assert one.key_pem != two.key_pem and one.sha256 != two.sha256
    assert parsed(one).serial_number != parsed(two).serial_number


def test_common_name_of_the_model():
    """CN "Shelly <model>" with the model cleaned and capped; "Shelly" without a usable model."""
    assert device_cert.common_name("SNSW-001X16EU") == "Shelly SNSW-001X16EU"
    assert device_cert.common_name("Plus <1>\n\x00PM") == "Shelly Plus 1PM"
    assert device_cert.common_name("A" * 100) == "Shelly " + "A" * device_cert.MODEL_MAX
    for model in (None, "", "<>", 42):
        assert device_cert.common_name(model) == "Shelly"
    cert = parsed(device_cert.create("192.168.1.10", None))
    assert cert.subject.rfc4514_string() == "CN=Shelly"


def test_the_key_is_not_part_of_the_repr():
    """The object that carries the key leaves it out of its repr; no IP address: ValueError."""
    made = device_cert.create("192.168.1.10")
    assert made.key_pem not in repr(made) and "key_pem" not in repr(made)
    with pytest.raises(ValueError):
        device_cert.create("shelly.local")


# ---------------------------------------------------------------- Upload and removal (real transport)


def put_device(answers=None):
    """/rpc of a Shelly that takes certificate and key (answers: method -> result of the last piece)."""
    answers = answers or {}

    def answer(_request, body):
        method, params = body["method"], body["params"]
        if method in ("Shelly.PutHTTPServerCert", "Shelly.PutHTTPServerKey"):
            restart = answers.get(method, method == "Shelly.PutHTTPServerKey")
            return {"id": body["id"], "result": {"len": len(params.get("data") or ""), "restart_required": restart}}
        return rpc_by_method({"Shelly.Reboot": {}})(_request, body)
    return answer


async def test_upload_in_pieces_with_append():
    """Certificate, then key, each in pieces of at most 1024 characters: the first with
    append false, every further one with append true; the pieces make up the PEM texts.
    The answer of the last piece decides (restart_required)."""
    made = device_cert.create("192.168.1.10", "SNSW-001X16EU")
    async with aiohttp.ClientSession() as session, FakeDevice(routes={"/rpc": put_device()}) as dev:
        assert await real_put(session, dev.origin, made.cert_pem, made.key_pem, None) is True
        bodies = [r[3] for r in dev.requests]
    for method, pem in (("Shelly.PutHTTPServerCert", made.cert_pem), ("Shelly.PutHTTPServerKey", made.key_pem)):
        pieces = [b["params"] for b in bodies if b["method"] == method]
        assert "".join(p["data"] for p in pieces) == pem
        assert all(len(p["data"]) <= shelly.PUT_CHUNK for p in pieces)
        assert [p["append"] for p in pieces] == [False] + [True] * (len(pieces) - 1)
    assert len([b for b in bodies if b["method"] == "Shelly.PutHTTPServerCert"]) >= 1
    assert bodies[0]["method"] == "Shelly.PutHTTPServerCert" and bodies[-1]["method"] == "Shelly.PutHTTPServerKey"
    long_pem = "x" * 2500
    async with aiohttp.ClientSession() as session, FakeDevice(routes={"/rpc": put_device()}) as dev:
        await real_put(session, dev.origin, long_pem, "k", None)
        sizes = [len(r[3]["params"]["data"]) for r in dev.requests if r[3]["method"] == "Shelly.PutHTTPServerCert"]
    assert sizes == [1024, 1024, 452]
    async with aiohttp.ClientSession() as session, FakeDevice(routes={"/rpc": put_device(
            {"Shelly.PutHTTPServerKey": False})}) as dev:
        assert await real_put(session, dev.origin, made.cert_pem, made.key_pem, None) is False


async def test_removal_sends_null():
    """The removal is one Shelly.PutHTTPServerCert with data null."""
    async with aiohttp.ClientSession() as session, FakeDevice(routes={"/rpc": put_device(
            {"Shelly.PutHTTPServerCert": True})}) as dev:
        assert await REAL_REMOVE(session, dev.origin, None) is True
        assert [r[3] for r in dev.requests] == [
            {"id": 1, "method": "Shelly.PutHTTPServerCert", "params": {"data": None}}
        ]


def key_requests(dev):
    """The requests to the test server that carry a piece of the private key."""
    return [r for r in dev.requests if r[3] and r[3].get("method") == "Shelly.PutHTTPServerKey"]


@pytest.mark.parametrize(("protected", "stored"), [
    (False, None), (False, "secret-pw"), (True, "secret-pw"), (True, None), (True, "wrong-pw"),
])
async def test_the_key_travels_once_over_http(protected, stored):
    """Over plain HTTP the key goes out exactly once. With a stored password a cheap unsigned
    request (Shelly.GetStatus) fetches the challenge first and the key is signed from the
    start with that fresh nonce; a refused password raises AuthError and the key is not sent
    again; without one, a protected Shelly answers 401 to the key (PASSWORD_NEEDED), not
    repeated either. An unprotected Shelly takes the key unsigned."""
    made = device_cert.create("192.168.1.10")
    auth = shelly.DeviceAuth(gen=2, password=stored) if stored else None
    rpc = put_device()
    routes = {"/rpc": lambda request, body: {"id": 1, "result": {}} if body["method"] == "Shelly.GetStatus"
              else rpc(request, body)}
    async with aiohttp.ClientSession() as session, FakeDevice(
            routes=routes, password="secret-pw" if protected else None) as dev:
        if stored == "wrong-pw" or (protected and stored is None):
            with pytest.raises(shelly.AuthError) as refused:
                await REAL_PUT_KEY(session, dev.origin, made.key_pem, auth)
            expected = shelly.PASSWORD_NEEDED if stored is None else "The Shelly rejected the password"
            assert str(refused.value) == expected
        else:
            assert await REAL_PUT_KEY(session, dev.origin, made.key_pem, auth) is True
        sent = key_requests(dev)
    assert len(sent) == 1 and sent[0][3]["params"]["data"] == made.key_pem
    before = [r[3]["method"] for r in dev.requests if r[3]][:-1]
    assert before == (["Shelly.GetStatus"] if stored else [])
    signed = sent[0][2] is not None
    assert signed is (protected and stored is not None)
    if signed:
        assert f'nonce="{dev.nonces[0]}"' in sent[0][2]  # the nonce of the challenge request, used once


async def test_sign_in_block_before_the_key():
    """A Shelly that blocks sign-ins (429) to the challenge request twice: AuthBlockedError, the
    key is never sent; a 429 to the signed key itself is not answered by sending it again."""
    made = device_cert.create("192.168.1.10")
    auth = shelly.DeviceAuth(gen=2, password="secret-pw")
    for blocked in (lambda _signed, body: body["method"] == "Shelly.GetStatus",
                    lambda signed, body: signed and body["method"] == "Shelly.PutHTTPServerKey"):
        async with aiohttp.ClientSession() as session, FakeDevice(
                routes={"/rpc": put_device()}, password="secret-pw", blocked=blocked) as dev:
            original = shelly.AUTH_BLOCK_WAIT_S
            shelly.AUTH_BLOCK_WAIT_S = 0
            try:
                with pytest.raises(shelly.AuthBlockedError):
                    await REAL_PUT_KEY(session, dev.origin, made.key_pem, auth)
            finally:
                shelly.AUTH_BLOCK_WAIT_S = original
            assert len(key_requests(dev)) <= 1


SHELLY_ANSWER = {"gen": 2, "id": "shellyplus1-aabbcc00000a", "mac": "AABBCC00000A", "app": "Plus1",
                 "model": "SNSW-001X16EU", "ver": "2.0.0", "fw_id": "20261201-1/2.0.0", "auth_en": False}


async def real_device(mgr, net, monkeypatch, rpc, **device):
    """Kitchen (A, firmware 2.0.0) at a local test server over the real transport."""
    await capable(mgr, net, A)
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    monkeypatch.setattr(shelly, "put_server_certificate", REAL_PUT_CERT)
    monkeypatch.setattr(shelly, "put_server_key", REAL_PUT_KEY)
    monkeypatch.setattr(shelly, "remove_server_certificate", REAL_REMOVE)
    routes = {"/shelly": {**SHELLY_ANSWER, **device.pop("answer", {})}, "/rpc": rpc}
    return FakeDevice(routes=routes, **device)


@pytest.mark.parametrize(("error", "text"), [
    ({"code": -103, "message": "Invalid argument: key"}, "Invalid argument: key (code -103)"),
    ({"code": -114, "message": "-114: Resource unavailable"}, "Resource unavailable (code -114)"),
    ({"code": -103, "message": "Invalid argument 'data': {key}"}, "code -103"),
    ({"message": "Bad data -----BEGIN PRIVATE KEY-----"}, manager_installs.CERT_ANSWER_WITHHELD),
])
async def test_device_refuses_the_key(mgr, net, monkeypatch, caplog, error, text):
    """The Shelly refuses the key with an error object: CERT_REJECTED with its own answer (an
    answer that might echo the key: only its code, or CERT_ANSWER_WITHHELD), nothing pinned,
    no restart, the origin unchanged, the certificate taken without its key withdrawn again
    (data null, no restart); the key is in no error and no log line."""
    caplog.set_level(logging.DEBUG)
    keys = []
    create = device_cert.create

    def recorded(*args, **kwargs):
        made = create(*args, **kwargs)
        keys.append(made.key_pem)
        return made

    monkeypatch.setattr(device_cert, "create", recorded)

    def answer(request, body):
        if body["method"] == "Shelly.PutHTTPServerKey":
            echo = {k: v.replace("{key}", body["params"]["data"][28:90]) if isinstance(v, str) else v
                    for k, v in error.items()}
            return web.json_response({"id": body["id"], "error": echo}, status=400)
        return put_device()(request, body)

    async with aiohttp.ClientSession() as session, await real_device(mgr, net, monkeypatch, answer) as dev:
        mgr.session = session
        mgr.devices[A]["origin"] = dev.origin
        job = await run(mgr, A, manager_installs.CERT_SETUP)
        methods = [r[3]["method"] for r in dev.requests if r[3]]
        last = dev.requests[-1][3]
    assert job["finished"] and job["ok"] is False
    assert job["error"] == manager_installs.CERT_REJECTED.format(error=text)
    assert "Shelly.Reboot" not in methods and methods.count("Shelly.PutHTTPServerKey") == 1
    assert last == {"id": 1, "method": "Shelly.PutHTTPServerCert", "params": {"data": None}}  # withdrawn
    assert "withdrawn" in caplog.text
    assert "tls" not in mgr.devices[A] and mgr.devices[A]["origin"] == dev.origin
    assert keys and keys[0] not in caplog.text and keys[0] not in json.dumps(mgr.public_state())
    assert A not in mgr.restarting


async def test_device_refuses_the_removal(mgr, net, monkeypatch, make_certificate):
    """A refused removal (over the pinned https origin of the real transport): CERT_REMOVE_REJECTED
    with the device's answer; the pin stays, no restart."""
    server = make_certificate("shelly-removal")

    def answer(_request, body):
        return web.json_response(
            {"id": body["id"], "error": {"code": -108, "message": "Busy"}}, status=500)

    async with aiohttp.ClientSession() as session, await real_device(
            mgr, net, monkeypatch, answer, ssl=server.server_context()) as dev:
        mgr.session = session
        hall = mgr.devices[A]
        hall["origin"] = dev.origin
        hall["tls"] = {"sha256": server.sha256.hex(), "since": "2026-12-01", "issuer": "CN=x, O=Allterco"}
        mgr._rebuild_pins()
        job = await run(mgr, A, manager_installs.CERT_REMOVE)
        methods = [r[3]["method"] for r in dev.requests if r[3]]
    assert job["error"] == manager_installs.CERT_REMOVE_REJECTED.format(error="Busy (code -108)")
    assert methods == ["Shelly.PutHTTPServerCert"] and hall["tls"]["sha256"] == server.sha256.hex()


async def test_password_needed_sends_nothing(mgr, net, monkeypatch):
    """A protected Shelly without a stored password: the existing "password needed" text,
    only its /shelly answer was read – no certificate, no key, no restart."""
    async with aiohttp.ClientSession() as session, await real_device(
            mgr, net, monkeypatch, put_device(), password="secret-pw", answer={"auth_en": True}) as dev:
        mgr.session = session
        mgr.devices[A]["origin"] = dev.origin
        job = await run(mgr, A, manager_installs.CERT_SETUP)
        paths = [r[1] for r in dev.requests]
    assert job["error"] == shelly.PASSWORD_NEEDED and paths == ["/shelly"]


async def test_device_with_a_stored_password_takes_it(mgr, net, monkeypatch):
    """With the stored password the pieces are signed (Digest) and the job goes on to the restart."""
    async with aiohttp.ClientSession() as session, await real_device(
            mgr, net, monkeypatch, put_device(), password="secret-pw", answer={"auth_en": True},
            realm="shellyplus1-aabbcc00000a") as dev:
        mgr.session = session
        mgr.devices[A]["origin"] = dev.origin
        mgr.credentials.store(A, mgr.credentials.candidate(2, "shellyplus1-aabbcc00000a", "secret-pw"))
        monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0)
        monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
        job = await run(mgr, A, manager_installs.CERT_SETUP)
        signed = [r for r in dev.requests if r[2] is not None]
        keys = key_requests(dev)
    assert "Shelly.Reboot" in [r[3]["method"] for r in signed]
    assert len(keys) == 1 and keys[0][2] is not None  # the key once, signed from the start
    assert job["error"] == manager_installs.CERT_TIMEOUT  # nothing at port 443 of the test server's address


async def test_password_refused_for_the_key_sends_it_once(mgr, net, monkeypatch, caplog):
    """The Shelly takes the certificate, then refuses the stored password for the key (its
    password changed meanwhile): the job ends with the refused password, the key went out
    once, nothing pinned, no restart; the withdrawal of the certificate is refused as well
    and logged."""
    caplog.set_level(logging.INFO)
    fakes = []

    def answer(request, body):
        if body["method"] == "Shelly.PutHTTPServerCert":
            fakes[0].password = "changed-pw"  # this piece was signed correctly; the next ones are not
        return put_device()(request, body)

    fake = await real_device(mgr, net, monkeypatch, answer, password="secret-pw", answer={"auth_en": True},
                             realm="shellyplus1-aabbcc00000a")
    fakes.append(fake)
    async with aiohttp.ClientSession() as session, fake as dev:
        mgr.session = session
        mgr.devices[A]["origin"] = dev.origin
        mgr.credentials.store(A, mgr.credentials.candidate(2, "shellyplus1-aabbcc00000a", "secret-pw"))
        job = await run(mgr, A, manager_installs.CERT_SETUP)
        methods = [r[3]["method"] for r in dev.requests if r[3]]
    assert job["error"] == "The Shelly rejected the password" and "tls" not in mgr.devices[A]
    assert methods.count("Shelly.PutHTTPServerKey") == 1 and "Shelly.Reboot" not in methods
    assert "could not be withdrawn" in caplog.text


# ---------------------------------------------------------------- The job (FakeNet Shellys)


async def test_setup_pins_the_new_certificate(mgr, net, shelly_certs, caplog):
    """Set up on an http device: upload over http, Shelly.Reboot, the certificate read at
    <ip>:443 equals the new one → origin https://<ip>:443, pin {sha256, since, at, issuer,
    created}, event certificate_created and an app log line. The state shows origin "app"."""
    caplog.set_level(logging.INFO)
    await capable(mgr, net, A)
    assert {d["id"]: d for d in mgr.public_state()["devices"]}[A]["cert_offer"] == "setup"
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    kitchen = mgr.devices[A]
    assert job["ok"] is True and job["error"] is None and job["finished"] and job["step"] == "verify"
    assert net.put_calls[0][2] == KITCHEN_HTTP and net.reboots == [A]
    assert kitchen["origin"] == "https://192.168.1.10:443"
    pin = kitchen["tls"]
    assert pin["created"] is True and pin["issuer"] == "CN=Shelly SNSW-001X16EU"
    assert pin["sha256"] == net.https[A].hex() and manager_core.valid_pin(pin)
    assert job["sha256"] == manager_core.fingerprint(pin["sha256"])
    assert job["not_after"] > job["not_before"] and job["after"] is None
    assert manager_core.cert_state(kitchen) == manager_core.CERT_STATE_TRUSTED
    cert = manager_core.cert_view(kitchen)
    assert cert["origin"] == "app" and cert["issuer"] == "CN=Shelly SNSW-001X16EU"
    entry = mgr.events.entries[-1]
    assert entry["action"] == "certificate_created" and entry["user"] == "alice" and "replaced" not in entry
    assert entry["fingerprint"] == manager_core.short_fingerprint(pin["sha256"])
    assert "HTTPS certificate" in caplog.text and A not in mgr.restarting
    await mgr.check_device(A)  # reached over HTTPS with the new pin
    assert mgr.devices[A]["status"] != manager_core.STATUS_ERROR and net.asked[-1].startswith("https://")


async def test_the_key_never_leaves_the_job(mgr, net, shelly_certs, monkeypatch, caplog):
    """The private key is in no log line, no event, not in state.json, not in public_state and
    not in an error – for a success and for a failure."""
    caplog.set_level(logging.DEBUG)
    keys = []
    create = device_cert.create

    def recorded(*args, **kwargs):
        made = create(*args, **kwargs)
        keys.append(made.key_pem)
        return made

    monkeypatch.setattr(device_cert, "create", recorded)
    await capable(mgr, net, A, C)
    await run(mgr, A, manager_installs.CERT_SETUP)
    net.boot[C] = "other"
    failed = await run(mgr, C, manager_installs.CERT_SETUP)
    assert failed["error"] == manager_installs.CERT_MISMATCH
    assert len(keys) == 2 and net.held[A]["key"] == keys[0]
    mgr.save()
    files = data_paths.STATE_FILE.read_text() + data_paths.EVENTS_FILE.read_text()
    shown = json.dumps(mgr.public_state()) + json.dumps(mgr.events.entries) + caplog.text + str(failed)
    for key in keys:
        lines = [line for line in key.splitlines() if "-----" not in line]
        assert not [line for line in lines if line in files or line in shown]
    assert "PRIVATE KEY" not in files + shown


async def test_upload_not_taken_over_is_rejected(mgr, net, shelly_certs):
    """restart_required false after the key: CERT_REJECTED, nothing pinned, no restart."""
    await capable(mgr, net, A)
    net.put_restart = False
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["error"] == manager_installs.CERT_REJECTED.format(error=manager_installs.CERT_NO_RESTART)
    assert job["step"] == "send" and not net.reboots and "tls" not in mgr.devices[A]
    assert mgr.devices[A]["origin"] == KITCHEN_HTTP and not mgr.events.entries[-1].get("action")


async def test_no_answer_over_https_is_a_timeout(mgr, net, shelly_certs):
    """The Shelly does not answer over HTTPS after its restart: CERT_TIMEOUT, nothing pinned."""
    await capable(mgr, net, A)
    net.boot[A] = "silent"
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["error"] == manager_installs.CERT_TIMEOUT and net.reboots == [A]
    assert "tls" not in mgr.devices[A] and mgr.devices[A]["origin"] == KITCHEN_HTTP


async def test_another_certificate_is_a_mismatch(mgr, net, shelly_certs):
    """Another certificate after the restart: CERT_MISMATCH, nothing pinned, origin unchanged."""
    await capable(mgr, net, A)
    net.boot[A] = "other"
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["error"] == manager_installs.CERT_MISMATCH and job["ok"] is False
    assert "tls" not in mgr.devices[A] and mgr.devices[A]["origin"] == KITCHEN_HTTP
    assert manager_core.cert_view(mgr.devices[A]) is None


async def test_certificate_of_the_device_before_its_restart_is_not_compared(mgr, net, shelly_certs, monkeypatch):
    """A certificate read right after the restart command, before the device went down, is the one
    from before the restart: it is read again until the new one shows."""
    await capable(mgr, net, A)
    reads = []
    real_read = manager_installs.device_tls.read_certificate

    async def read(ip, port=443):
        reads.append(ip)
        if len(reads) < 3:  # its factory certificate until the restart takes effect
            return manager_installs.device_tls.CertificateInfo(FACTORY_CERT, "CN=shelly, O=Allterco", None, None)
        return await real_read(ip, port)

    monkeypatch.setattr(manager_installs.device_tls, "read_certificate", read)
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["ok"] is True and len(reads) == 3


async def test_replace_over_the_pinned_origin(mgr, net, shelly_certs):
    """Replace a trusted factory certificate: everything over the pinned https origin, the new
    pin replaces the old one (created), event with replaced true."""
    hall = await trusted_hall(mgr, net)
    assert manager_core.cert_view(hall)["origin"] == "factory"
    assert mgr.cert_offer(B) == "manage"
    job = await run(mgr, B, manager_installs.CERT_REPLACE)
    assert job["ok"] is True and {call[2] for call in net.put_calls} == {HALL_HTTPS}
    assert hall["origin"] == HALL_HTTPS and hall["tls"]["created"] is True
    assert hall["tls"]["sha256"] == net.https[B].hex() != CERT_ONE.hex()
    entry = mgr.events.entries[-1]
    assert entry["action"] == "certificate_created" and entry["replaced"] is True
    await mgr.check_device(B)
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_TRUSTED


async def test_replace_with_a_mismatch_keeps_the_old_pin(mgr, net, shelly_certs):
    """A replaced certificate that differs after the restart: the old pin stays, the presented
    certificate is kept for the review (state changed)."""
    hall = await trusted_hall(mgr, net)
    net.boot[B] = "other"
    job = await run(mgr, B, manager_installs.CERT_REPLACE)
    assert job["error"] == manager_installs.CERT_MISMATCH
    assert hall["tls"]["sha256"] == CERT_ONE.hex() and manager_core.cert_state(hall) == manager_core.CERT_STATE_CHANGED


async def test_remove_with_a_factory_certificate_afterwards(mgr, net, shelly_certs):
    """Remove: data null over the pinned origin, restart; the pin is gone, the certificate the
    device presents then is kept for the trust dialog (untrusted), after "factory"; event."""
    hall = await trusted_hall(mgr, net)
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["ok"] is True and job["after"] == "factory" and net.reboots == [B]
    assert net.put_calls == [(B, "Shelly.PutHTTPServerCert", HALL_HTTPS)]
    assert "tls" not in hall and hall["origin"] == HALL_HTTPS
    assert hall["tls_seen"]["sha256"] == FACTORY_CERT.hex()
    assert manager_core.cert_state(hall) == manager_core.CERT_STATE_UNTRUSTED
    entry = mgr.events.entries[-1]
    assert entry["action"] == "certificate_removed" and entry["after"] == "factory" and entry["user"] == "alice"
    assert mgr.cert_offer(B) is None


async def test_remove_with_https_off_afterwards(mgr, net, shelly_certs):
    """Remove on a device without a factory certificate: port 443 refuses, the same device answers
    over plain HTTP → straight back to http (after "http"): origin http://<ip>:80, no pin, no
    https_off, no certificate state; logged as certificate_removed, then back_to_http."""
    hall = await trusted_hall(mgr, net)
    hall["new_ip"] = {"at": 1}
    net.boot[B] = "http"
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["ok"] is True and job["after"] == "http"
    assert len(net.http_probes) >= manager_installs.CERT_HTTP_SEEN
    assert hall["origin"] == "http://192.168.1.11:80"
    assert not {"tls", "tls_seen", "https_off", "new_ip"} & hall.keys()
    assert manager_core.cert_state(hall) is None and manager_core.cert_view(hall) is None
    removed, back = mgr.events.entries[-2:]
    assert removed["action"] == "certificate_removed" and removed["after"] == "http"
    assert back["action"] == "back_to_http" and back["user"] == "alice"
    with pytest.raises(ValueError, match=manager_checks.HTTP_NOT_OFF):
        await mgr.back_to_http(B, acknowledged=True, user="u")


async def test_remove_without_an_answer(mgr, net, shelly_certs):
    """Neither a certificate nor HTTP within the limit: CERT_REMOVE_TIMEOUT, after None; the pin is
    gone all the same (the device restarts without it), the removal is logged as a warning."""
    hall = await trusted_hall(mgr, net)
    net.boot[B] = "silent"
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["error"] == manager_installs.CERT_REMOVE_TIMEOUT and job["after"] is None
    assert "tls" not in hall and hall["origin"] == HALL_HTTPS
    entry = mgr.events.entries[-1]
    assert entry["action"] == "certificate_removed" and entry["severity"] == "warning"


async def test_removal_not_taken_over(mgr, net, shelly_certs):
    """restart_required false to the removal: CERT_REMOVE_REJECTED, the pin stays, no restart."""
    hall = await trusted_hall(mgr, net)
    net.put_restart = False
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["error"] == manager_installs.CERT_REMOVE_REJECTED.format(error=manager_installs.CERT_NO_RESTART)
    assert not net.reboots and hall["tls"]["sha256"] == CERT_ONE.hex()


async def test_another_shelly_at_the_address_gets_nothing(mgr, net, shelly_certs):
    """Another Shelly answers at the address: refused at its /shelly answer, nothing sent."""
    await capable(mgr, net, A)
    net.other_device[A] = {"mac": "FFFFFFFFFFFF", "gen": 2}
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["error"] == shelly.ANOTHER_SHELLY and not net.put_calls and not net.reboots


async def test_one_job_at_a_time_and_the_device_is_held(mgr, net, shelly_certs):
    """While a job runs the device counts as restarting (row, checks refused), every other
    certificate action is refused with CERT_JOB_RUNNING; a finished job is replaced by the next
    and closed only once finished."""
    await capable(mgr, net, A, B)
    mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    state = {d["id"]: d for d in mgr.public_state()["devices"]}
    assert state[A]["activity"] == manager_core.ACTIVITY_RESTARTING
    assert state[B]["cert_blocker"] == manager_checks.CERT_JOB_RUNNING
    assert mgr.public_state()["cert_job"]["step"] == "create" and "user" not in mgr.public_state()["cert_job"]
    with pytest.raises(ShellyError, match=manager_checks.CERT_JOB_RUNNING):
        mgr.reserve_certificate(B, manager_installs.CERT_SETUP, "u")
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RESTARTING]):
        mgr.reserve_check("device", A)
    mgr.clear_cert_job()
    assert mgr.cert_job is not None  # still running
    await mgr.run_certificate_job()
    assert A not in mgr.restarting and mgr.cert_blocker(B) is None
    mgr.clear_cert_job()
    assert mgr.cert_job is None and mgr.public_state()["cert_job"] is None


@pytest.mark.parametrize("busy", ["password", "backup_run", "schedule", "first_start", "import", "install", "trust"])
async def test_busy_device_or_app_refuses_with_the_blocker(mgr, net, shelly_certs, busy):
    """Work on the device or app-wide work that a certificate job must wait for: offered, but
    refused with the existing blocker text (cert_blocker), nothing sent."""
    await capable(mgr, net, A)
    if busy == "password":
        mgr.password_actions[A] = 1
    elif busy == "backup_run":
        mgr.backup_job = {"finished": False}
    elif busy == "schedule":
        mgr.schedule_running = "Night"
    elif busy == "first_start":
        mgr.first_start_open = True
    elif busy == "import":
        mgr._import_storing = True
    elif busy == "install":
        mgr.installing.add(A)
    else:
        mgr._trusting.add(A)
    blocker = mgr.cert_blocker(A)
    assert blocker and mgr.cert_offer(A) == "setup"
    with pytest.raises(ShellyError) as refused:
        mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    assert str(refused.value) == blocker and mgr.cert_job is None and A not in mgr.restarting


async def test_what_is_offered(mgr, net):
    """cert_offer: setup for an http Gen2+ device on firmware 2.0+; manage for a trusted https one;
    nothing for Gen1, older firmware, a battery device, removed, ignored, another Shelly at the
    address, an address issue, an untrusted, changed or switched-off certificate."""
    net.https[B] = CERT_ONE
    await capable(mgr, net, A, B)
    kitchen, hall = mgr.devices[A], mgr.devices[B]
    assert mgr.cert_offer(A) == "setup" and mgr.cert_offer(B) is None  # B: not trusted yet
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    await mgr.check_device(B)
    assert mgr.cert_offer(B) == "manage" and mgr.cert_blocker(B) is None
    hall["tls_seen"] = {**manager_core.seen_entry(net.certificate(B)), "sha256": "ff" * 32}
    assert mgr.cert_offer(B) is None  # changed
    hall.pop("tls_seen")
    hall["https_off"] = {"at": 1}
    assert mgr.cert_offer(B) is None
    for field, value in (("gen", 1), ("version", "1.7.0"), ("version", "2.0.0-beta1x"), ("version", None),
                         ("battery", True), ("removed", 1), ("ignored", True),
                         ("address_issue", {"reason": "x", "message": "y"}), ("other_shelly", {"at": 1}),
                         ("origin", None)):
        before = kitchen.get(field)
        kitchen[field] = value
        expected = "setup" if (field, value) == ("version", "2.0.0-beta1x") else None
        assert mgr.cert_offer(A) == expected, field
        assert mgr.cert_blocker(A) is None
        kitchen[field] = before
    assert mgr.cert_offer(A) == "setup"
    kitchen["version"] = "2.4.1"
    assert mgr.cert_offer(A) == "setup"


async def test_refusals_of_the_request(mgr, net, shelly_certs):
    """The kind must fit the certificate state (CERT_STATE_MOVED), the device must be able to take
    one (CERT_NOT_SUPPORTED); an unknown kind is a ValueError."""
    hall = await trusted_hall(mgr, net)
    with pytest.raises(ShellyError, match=manager_checks.CERT_STATE_MOVED):
        mgr.reserve_certificate(B, manager_installs.CERT_SETUP, "u")
    with pytest.raises(ShellyError, match=manager_checks.CERT_STATE_MOVED):
        mgr.reserve_certificate(A, manager_installs.CERT_REPLACE, "u")
    with pytest.raises(ShellyError, match=manager_checks.CERT_STATE_MOVED):
        mgr.reserve_certificate(A, manager_installs.CERT_REMOVE, "u")
    hall["battery"] = True
    with pytest.raises(ShellyError, match=re.escape(manager_checks.CERT_NOT_SUPPORTED)):
        mgr.reserve_certificate(B, manager_installs.CERT_REMOVE, "u")
    mgr.devices[A]["version"] = "1.7.0"
    with pytest.raises(ShellyError, match=re.escape(manager_checks.CERT_NOT_SUPPORTED)):
        mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    with pytest.raises(ValueError):
        mgr.reserve_certificate(A, "renew", "u")
    assert mgr.cert_job is None and not mgr.restarting


async def test_firmware_reported_now_decides(mgr, net, shelly_certs):
    """The device reports firmware older than 2.0.0 when the job asks it: CERT_NOT_SUPPORTED, nothing sent."""
    await capable(mgr, net, A)
    net.devices[A] = ("Kitchen", "192.168.1.10", "1.7.0", "1.7.0")
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["error"] == manager_checks.CERT_NOT_SUPPORTED and not net.put_calls


async def test_shutdown_cancels_the_job(mgr, net, shelly_certs):
    """The job runs as background work of the UI app: cancelled at shutdown, it ends finished and
    releases the device."""
    await capable(mgr, net, A)
    net.boot[A] = "silent"
    mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    task = asyncio.create_task(mgr.run_certificate_job())
    while not net.reboots:
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr.cert_job["finished"] and mgr.cert_job["ok"] is False and A not in mgr.restarting
    assert "tls" not in mgr.devices[A]


# ---------------------------------------------------------------- Waits, races and failures of the job


async def test_full_check_waits_for_the_whole_job(mgr, net, shelly_certs, monkeypatch):
    """A full check during a job that lasts longer than RESTART_END_S does not reach the device
    before the job has ended (the hold of a running certificate job is waited for without
    that cap); the other devices are checked meanwhile."""
    await capable(mgr, net, A, B)
    monkeypatch.setattr(manager_core, "RESTART_END_S", 0.02)
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.4)
    net.boot[A] = "silent"
    mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    job = asyncio.create_task(mgr.run_certificate_job())
    while not net.reboots:
        await asyncio.sleep(0.005)
    asked = []
    fake_info = shelly.device_info

    async def recorded(session, origin, *args, **kwargs):
        asked.append((origin, mgr.cert_job["finished"]))
        return await fake_info(session, origin, *args, **kwargs)

    monkeypatch.setattr(shelly, "device_info", recorded)
    await asyncio.gather(job, mgr.scan())
    kitchen = [finished for origin, finished in asked if origin == KITCHEN_HTTP]
    assert kitchen and all(kitchen)
    assert any(origin != KITCHEN_HTTP and not finished for origin, finished in asked)
    assert mgr.cert_job["error"] == manager_installs.CERT_TIMEOUT


def presenting(monkeypatch, old, reads=15):
    """device_tls.read_certificate of the job: one missed read (a blip), then the certificate old
    for reads polls (longer than RESTART_DOWN_S), then what the device really presents."""
    count = []
    real_read = manager_installs.device_tls.read_certificate

    async def read(ip, port=443):
        count.append(ip)
        if len(count) == 1:
            raise TimeoutError()
        if len(count) <= reads:
            return manager_installs.device_tls.CertificateInfo(old, "CN=Shelly SNSW-001X16EU", None, None)
        return await real_read(ip, port)

    monkeypatch.setattr(manager_installs.device_tls, "read_certificate", read)
    return count


async def test_replace_waits_while_the_old_certificate_is_presented(mgr, net, shelly_certs, monkeypatch):
    """Replace: after a missed read the device still presents the replaced certificate beyond
    RESTART_DOWN_S (it restarts late): not taken as the result – the new one that follows is
    compared and pinned."""
    hall = await trusted_hall(mgr, net)
    count = presenting(monkeypatch, CERT_ONE)
    job = await run(mgr, B, manager_installs.CERT_REPLACE)
    assert job["ok"] is True and len(count) > 15
    assert hall["tls"]["sha256"] == net.https[B].hex() != CERT_ONE.hex()


async def test_removal_waits_while_the_removed_certificate_is_presented(mgr, net, shelly_certs, monkeypatch):
    """Removal of a certificate made by the app: after a missed read the device still presents it
    beyond RESTART_DOWN_S – never kept as the certificate after the restart; the factory one
    that follows is (after "factory")."""
    await capable(mgr, net, A)
    await run(mgr, A, manager_installs.CERT_SETUP)
    kitchen = mgr.devices[A]
    made = bytes.fromhex(kitchen["tls"]["sha256"])
    count = presenting(monkeypatch, made)
    job = await run(mgr, A, manager_installs.CERT_REMOVE)
    assert job["ok"] is True and job["after"] == "factory" and len(count) > 15
    assert kitchen["tls_seen"]["sha256"] == FACTORY_CERT.hex() != made.hex()


async def test_removal_of_a_factory_certificate_may_find_it_again(mgr, net, shelly_certs, monkeypatch):
    """Removal of a pinned factory certificate: the device presents the same factory certificate
    after its restart – kept for the review (after "factory"), no timeout."""
    hall = await trusted_hall(mgr, net)
    count = presenting(monkeypatch, CERT_ONE, reads=1000)
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    assert job["ok"] is True and job["after"] == "factory" and len(count) > 1
    assert hall["tls_seen"]["sha256"] == CERT_ONE.hex() and "tls" not in hall


async def test_unexpected_error_of_the_job(mgr, net, shelly_certs, monkeypatch, caplog):
    """An error no code path expects (also a KeyError): unexpected_text as the job error, the
    traceback in the app log, the job finished, the device released, nothing sent."""
    await capable(mgr, net, A)

    def broken(*_args, **_kwargs):
        raise KeyError("origin")

    monkeypatch.setattr(device_cert, "create", broken)
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["finished"] and job["ok"] is False
    assert job["error"] == manager_core.unexpected_text(KeyError("origin"))
    record = next(r for r in caplog.records if "unexpected error of the certificate job" in r.getMessage())
    assert record.exc_info is not None
    assert A not in mgr.restarting and not net.put_calls


@pytest.mark.parametrize("change", ["removed", "moved"])
async def test_entry_gone_or_moved_during_the_job(mgr, net, shelly_certs, monkeypatch, change):
    """The entry is removed from the list (or merged) or gets another address while the device
    restarts: nothing is pinned (CERT_SKIP_UNKNOWN / CERT_STATE_MOVED), the newer origin stays."""
    await capable(mgr, net, A)
    kitchen = mgr.devices[A]
    fake_restart = shelly.restart

    async def restart(*args, **kwargs):
        await fake_restart(*args, **kwargs)
        if change == "removed":
            del mgr.devices[A]
        else:
            kitchen["origin"] = "http://192.168.1.20"

    monkeypatch.setattr(shelly, "restart", restart)
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    expected = manager_checks.CERT_SKIP_UNKNOWN if change == "removed" else manager_checks.CERT_STATE_MOVED
    assert job["error"] == expected and "tls" not in kitchen
    assert kitchen["origin"] == (KITCHEN_HTTP if change == "removed" else "http://192.168.1.20")


@pytest.mark.parametrize("change", ["removed", "moved"])
async def test_removal_keeps_the_pin_of_an_entry_gone_or_moved(mgr, net, shelly_certs, monkeypatch, change):
    """Removal: the entry is removed from the list or gets another address meanwhile: its pin is not
    dropped, no removal is logged."""
    hall = await trusted_hall(mgr, net)
    fake_restart = shelly.restart

    async def restart(*args, **kwargs):
        await fake_restart(*args, **kwargs)
        if change == "removed":
            del mgr.devices[B]
        else:
            hall["origin"] = "https://192.168.1.21:443"

    monkeypatch.setattr(shelly, "restart", restart)
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    expected = manager_checks.CERT_SKIP_UNKNOWN if change == "removed" else manager_checks.CERT_STATE_MOVED
    assert job["error"] == expected and hall["tls"]["sha256"] == CERT_ONE.hex()
    assert not [e for e in mgr.events.entries if e.get("action") == "certificate_removed"]


async def test_restart_refused_after_the_removal_keeps_the_pin(mgr, net, shelly_certs, monkeypatch):
    """The removal was taken, but the restart command never reaches the device: the pin stays,
    the error says the certificate changes at the next restart (CERT_REMOVE_NO_RESTART)."""
    hall = await trusted_hall(mgr, net)

    async def restart(*_args, **_kwargs):
        raise aiohttp.ConnectionTimeoutError("Connection timeout to host https://192.168.1.11:443")

    monkeypatch.setattr(shelly, "restart", restart)
    job = await run(mgr, B, manager_installs.CERT_REMOVE)
    prefix = manager_installs.CERT_REMOVE_NO_RESTART.split("{error}")[0]
    assert job["error"].startswith(prefix) and "Connection timeout" in job["error"]
    assert hall["tls"]["sha256"] == CERT_ONE.hex() and job["after"] is None and B not in mgr.restarting
    assert not [e for e in mgr.events.entries if e.get("action") == "certificate_removed"]
    # the confirmed removal is recorded for the pin: a later installation restart may switch to http
    assert hall[manager_installs.CERT_REMOVAL_PENDING]["sha256"] == CERT_ONE.hex()
    assert mgr._removal_pending(hall)


async def test_removal_record_is_dropped_by_a_new_pin_and_by_back_to_http(mgr, net, shelly_certs):
    """A recorded removal belongs to its pin: another pin (trusted or created) makes it void,
    and switching the device to http drops it."""
    hall = await trusted_hall(mgr, net)
    hall[manager_installs.CERT_REMOVAL_PENDING] = {"at": 1, "sha256": "cd" * 32}
    assert not mgr._removal_pending(hall)
    hall[manager_installs.CERT_REMOVAL_PENDING] = {"at": 1, "sha256": hall["tls"]["sha256"]}
    assert mgr._removal_pending(hall)
    mgr._removed_to_http(hall, "alice")
    assert manager_installs.CERT_REMOVAL_PENDING not in hall and not mgr._removal_pending(hall)


async def test_upload_not_taken_over_withdraws_the_certificate(mgr, net, shelly_certs):
    """The key answer does not ask for a restart: the certificate taken without a matching key is
    withdrawn again (data null), no restart."""
    await capable(mgr, net, A)
    net.put_restart = False
    await run(mgr, A, manager_installs.CERT_SETUP)
    assert [call[1] for call in net.put_calls] == [
        "Shelly.PutHTTPServerCert", "Shelly.PutHTTPServerKey", "Shelly.PutHTTPServerCert"]
    assert net.held[A] == "removed" and not net.reboots


async def test_setup_of_an_ipv6_device(mgr, net, shelly_certs):
    """A device at an IPv6 address: the certificate names it, it is read at that address and the
    pinned origin is https://[<ip>]:443."""
    await capable(mgr, net, A)
    name, _ip, version, offer = net.devices[A]
    net.devices[A] = (name, "fd00::10", version, offer)
    mgr.devices[A]["origin"] = "http://[fd00::10]"
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    kitchen = mgr.devices[A]
    assert job["ok"] is True and kitchen["origin"] == "https://[fd00::10]:443"
    assert net.put_calls[0][2] == "http://[fd00::10]"
    san = x509.load_pem_x509_certificate(net.held[A]["cert"].encode()).extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("fd00::10")]
    assert kitchen["tls"]["sha256"] == net.https[A].hex()


# ---------------------------------------------------------------- Fingerprint after the upload, set-up over https_on


async def test_failure_after_the_upload_keeps_the_fingerprint(mgr, net, shelly_certs):
    """Once the Shelly took certificate and key, the job holds the full fingerprint and the
    validity of the certificate sent – also when it fails afterwards (no answer over HTTPS):
    ok stays false, nothing is pinned. A refusal of the upload leaves them empty."""
    await capable(mgr, net, A, C)
    net.boot[A] = "silent"
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    held = ssl_sha256(net.held[A]["cert"])
    assert job["error"] == manager_installs.CERT_TIMEOUT and job["ok"] is False
    assert job["sha256"] == manager_core.fingerprint(held) and job["not_after"] > job["not_before"]
    assert "tls" not in mgr.devices[A]
    mgr.clear_cert_job()
    net.put_restart = False
    job = await run(mgr, C, manager_installs.CERT_SETUP)
    assert job["error"].startswith("The Shelly did not accept") and job["sha256"] is None and job["not_after"] is None


def ssl_sha256(cert_pem):
    """SHA-256 (hex) of a PEM certificate."""
    return hashlib.sha256(x509.load_pem_x509_certificate(cert_pem.encode()).public_bytes(
        serialization.Encoding.DER)).hexdigest()


async def test_setup_waits_while_the_certificate_seen_before_is_presented(mgr, net, shelly_certs, monkeypatch):
    """Set up on an http device with HTTPS on (https_on: the certificate it presented at the
    last check): after a missed read the device still presents that certificate beyond
    RESTART_DOWN_S – never compared as the result; the new one that follows is pinned."""
    await capable(mgr, net, A)
    kitchen = mgr.devices[A]
    kitchen["https_on"] = {"at": 1, "sha256": FACTORY_CERT.hex()}
    count = presenting(monkeypatch, FACTORY_CERT)
    job = await run(mgr, A, manager_installs.CERT_SETUP)
    assert job["ok"] is True and len(count) > 15 and "https_on" not in kitchen
    assert kitchen["tls"]["sha256"] == net.https[A].hex() != FACTORY_CERT.hex()


# ---------------------------------------------------------------- Set up on several devices (run)


async def run_many(mgr, device_ids, user="alice"):
    """Reserve and carry out a set-up run; returns the job."""
    mgr.reserve_certificate_run(device_ids, user)
    await mgr.run_certificate_run()
    return mgr.cert_job


async def test_run_sets_up_each_device_with_its_own_certificate(mgr, net, shelly_certs, monkeypatch, caplog):
    """Two http devices one after the other: each gets its own key and certificate for its own
    IP, is pinned and logged like a single set-up; the run lists both as ok with their full
    fingerprint and validity, the job ends finished, no device stays held, no key anywhere."""
    caplog.set_level(logging.DEBUG)
    await capable(mgr, net, A, C)
    keys = []
    create = device_cert.create

    def recorded(*args, **kwargs):
        made = create(*args, **kwargs)
        keys.append((args[0], made.key_pem))
        return made

    monkeypatch.setattr(device_cert, "create", recorded)
    job = await run_many(mgr, [A, C, A])
    run_state = job["run"]
    assert job["finished"] and job["kind"] == "setup" and job["id"] == C and run_state["index"] == 2
    assert run_state["total"] == 2 and run_state["pending"] == [] and [r["id"] for r in run_state["results"]] == [A, C]
    assert [ip for ip, _key in keys] == ["192.168.1.10", net.devices[C][1]] and keys[0][1] != keys[1][1]
    for result, device_id in zip(run_state["results"], (A, C), strict=True):
        dev = mgr.devices[device_id]
        assert result["result"] == "ok" and result["message"] == "" and result["sent"] is True
        assert result["name"] == dev["name"] and result["sha256"] == manager_core.fingerprint(dev["tls"]["sha256"])
        assert result["not_after"] > result["not_before"] and dev["origin"].startswith("https://")
    created = [e for e in mgr.events.entries if e.get("action") == "certificate_created"]
    assert [e["device"] for e in created] == [mgr.devices[A]["name"], mgr.devices[C]["name"]]
    assert all(e["user"] == "alice" for e in created) and net.reboots == [A, C] and not mgr.restarting
    view = mgr.public_state()["cert_job"]
    assert "user" not in view and view["run"]["total"] == 2
    shown = json.dumps(view) + json.dumps(mgr.events.entries) + caplog.text
    assert "PRIVATE KEY" not in shown
    for _ip, key in keys:
        assert not [line for line in key.splitlines() if "-----" not in line and line in shown]
    mgr.clear_cert_job()
    assert mgr.cert_job is None


async def test_run_goes_on_after_an_error_and_skips_with_reasons(mgr, net, shelly_certs):
    """An error of one device is its result (with the fingerprint of the certificate sent), the
    run goes on; devices that do not fit at their turn are skipped with the reason: removed
    from the list, reached over HTTPS already, no set-up offered, busy (cert_blocker)."""
    hall = await trusted_hall(mgr, net)
    await capable(mgr, net, C)
    d = "d" * 12
    mgr.devices[d] = {**mgr.devices[C], "name": "Gone", "mac": d.upper()}
    net.boot[A] = "other"
    mgr.installing.add(C)
    busy_text = mgr.cert_blocker(C)  # asked before the run: no job names CERT_JOB_RUNNING yet
    assert busy_text and busy_text != manager_checks.CERT_JOB_RUNNING
    mgr.reserve_certificate_run([A, B, C, d], "bob")
    mgr.devices.pop(d)
    await mgr.run_certificate_run()
    results = {r["id"]: r for r in mgr.cert_job["run"]["results"]}
    assert results[A]["result"] == "error" and results[A]["message"] == manager_installs.CERT_MISMATCH
    assert results[A]["sent"] is True and results[A]["sha256"] and results[A]["not_after"]
    assert results[B] == {"id": B, "name": hall["name"], "result": "skipped", "message": manager_installs.CERT_SKIP_HTTPS,
                          "sha256": None, "not_before": None, "not_after": None, "sent": False}
    assert results[C]["result"] == "skipped" and results[C]["message"] == busy_text and not results[C]["sent"]
    assert results[d]["result"] == "skipped" and results[d]["message"] == manager_checks.CERT_SKIP_UNKNOWN
    assert results[d]["name"] == "Gone" and net.reboots == [A] and mgr.cert_job["finished"]
    mgr.installing.discard(C)
    mgr.clear_cert_job()
    mgr.devices[C]["version"] = "1.7.0"
    job = await run_many(mgr, [C])
    assert job["run"]["results"][0]["message"] == manager_checks.CERT_NOT_SUPPORTED


async def test_run_holds_only_the_running_device(mgr, net, shelly_certs, monkeypatch):
    """During the run only the running device counts as restarting; the job describes it (id,
    index) with the devices after it pending, other certificate actions are refused with
    CERT_JOB_RUNNING, and another run cannot start."""
    await capable(mgr, net, A, C)
    seen = []
    real = manager_installs.Installs._create_certificate

    async def create(self, device_id, dev, job):
        run_state = job["run"]
        seen.append((device_id, set(self.restarting), run_state["index"], [p["id"] for p in run_state["pending"]]))
        assert self.cert_blocker(B if device_id == A else A) in (manager_checks.CERT_JOB_RUNNING, None)
        return await real(self, device_id, dev, job)

    monkeypatch.setattr(manager_installs.Installs, "_create_certificate", create)
    assert mgr.reserve_certificate_run([A, C], "u") == [A, C]
    assert mgr.cert_job["id"] == A and mgr.cert_job["run"]["index"] == 1 and not mgr.restarting
    with pytest.raises(ShellyError, match=manager_checks.CERT_JOB_RUNNING):
        mgr.reserve_certificate_run([C], "u")
    with pytest.raises(ShellyError, match=manager_checks.CERT_JOB_RUNNING):
        mgr.reserve_certificate(C, manager_installs.CERT_SETUP, "u")
    await mgr.run_certificate_run()
    assert seen == [(A, {A}, 1, [C]), (C, {C}, 2, [])] and not mgr.restarting
    assert mgr.cert_blocker(A) is None


async def test_run_skips_devices_asleep_unreachable_or_with_an_error(mgr, net, shelly_certs):
    """A device not reachable or with an error at its last check (health_blocker) is skipped at
    its turn with the reason – nothing is sent to it, it is not held; the next device goes on."""
    await capable(mgr, net, A, C)
    d = "d" * 12
    mgr.devices[d] = {**mgr.devices[C], "name": "Sleeper", "mac": d.upper()}
    mgr.devices[A]["unreachable"] = True
    mgr.devices[C].update(status=manager_core.STATUS_ERROR, device_failed=True)
    mgr.devices[d]["status"] = manager_core.STATUS_ASLEEP
    assert [mgr.cert_offer(i) for i in (A, C, d)] == ["setup"] * 3
    job = await run_many(mgr, [A, C, d])
    assert [(r["id"], r["result"], r["message"], r["sent"]) for r in job["run"]["results"]] == [
        (A, "skipped", manager_core.HEALTH_BLOCK_TEXTS["unreachable"], False),
        (C, "skipped", manager_core.HEALTH_BLOCK_TEXTS["device_error"], False),
        (d, "skipped", manager_core.HEALTH_BLOCK_TEXTS["asleep"], False),
    ]
    assert job["finished"] and not net.reboots and not net.put_calls and not mgr.restarting
    assert all("tls" not in mgr.devices[i] for i in (A, C, d))


async def test_run_sets_up_a_device_whose_last_check_failed_at_the_update_server(mgr, net, shelly_certs):
    """An error of the Shelly update server at the last check (no internet) is no error of the
    device: the run sets it up; an error of the device itself at its last check skips it."""
    await capable(mgr, net, A, C)
    net.offer_error = TimeoutError()
    await mgr.check_device(A)
    net.settings_error = shelly.AuthError("The Shelly rejected the password")
    await mgr.check_device(C)
    net.offer_error = net.settings_error = None
    assert [mgr.devices[i]["status"] for i in (A, C)] == [manager_core.STATUS_ERROR] * 2
    assert mgr.health_blocker(A) is None and mgr.health_blocker(C) == manager_core.HEALTH_BLOCK_ERROR
    job = await run_many(mgr, [A, C])
    assert [(r["id"], r["result"], r["message"], r["sent"]) for r in job["run"]["results"]] == [
        (A, "ok", "", True),
        (C, "skipped", manager_core.HEALTH_BLOCK_TEXTS["device_error"], False),
    ]
    assert "tls" in mgr.devices[A] and "tls" not in mgr.devices[C]


async def test_run_cancelled_at_shutdown_ends_finished(mgr, net, shelly_certs):
    """A run cancelled at the app stop ends finished: the running device is released, it and
    the devices after it keep no result (the devices not reached stay pending); closing the
    dialog while the run went on had no effect."""
    await capable(mgr, net, A, C)
    net.boot[A] = "silent"
    mgr.reserve_certificate_run([A, C], "u")
    job = mgr.cert_job
    task = asyncio.create_task(mgr.run_certificate_run())
    while not net.reboots:
        await asyncio.sleep(0.005)
    assert A in mgr.restarting
    mgr.clear_cert_job()
    assert mgr.cert_job is job and not job["finished"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr.cert_job is job and job["finished"] and A not in mgr.restarting and not mgr.restarting
    assert job["run"]["results"] == [] and [p["id"] for p in job["run"]["pending"]] == [C]
    assert net.reboots == [A] and "tls" not in mgr.devices[C]
    mgr.clear_cert_job()
    assert mgr.cert_job is None


async def test_closing_the_dialog_during_a_run_has_no_effect(mgr, net, shelly_certs, monkeypatch):
    """clear_cert_job while the run is reserved or at the turn of each device leaves the run as it
    is: every device gets its result."""
    await capable(mgr, net, A, C)
    real = manager_installs.Installs._create_certificate

    async def create(self, device_id, dev, job):
        self.clear_cert_job()
        assert self.cert_job is job
        return await real(self, device_id, dev, job)

    monkeypatch.setattr(manager_installs.Installs, "_create_certificate", create)
    mgr.reserve_certificate_run([A, C], "u")
    mgr.clear_cert_job()
    assert mgr.cert_job is not None
    await mgr.run_certificate_run()
    assert [r["result"] for r in mgr.cert_job["run"]["results"]] == ["ok", "ok"]


@pytest.mark.parametrize("devices", [None, "abc", [], [1], ["unknown"], ["x"] * (manager_installs.CERT_RUN_MAX + 1)])
async def test_run_request_must_name_known_devices(mgr, net, shelly_certs, devices):
    """A run needs a list of 1 to CERT_RUN_MAX IDs of known devices: else ValueError, nothing reserved."""
    await capable(mgr, net, A)
    with pytest.raises(ValueError, match="Choose at least one device"):
        mgr.reserve_certificate_run(devices, "u")
    assert mgr.cert_job is None and not mgr.restarting


async def test_single_job_has_no_run_and_a_run_job_is_not_run_alone(mgr, net, shelly_certs):
    """A single job carries "run": null; run_certificate_job does nothing for a reserved run and
    run_certificate_run nothing for a single job."""
    await capable(mgr, net, A, C)
    mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")
    assert mgr.public_state()["cert_job"]["run"] is None
    await mgr.run_certificate_run()
    assert not mgr.cert_job["finished"]
    await mgr.run_certificate_job()
    mgr.clear_cert_job()
    mgr.reserve_certificate_run([C], "u")
    await mgr.run_certificate_job()
    assert not mgr.cert_job["finished"] and not net.reboots[1:]
    await mgr.run_certificate_run()
    assert mgr.cert_job["finished"] and mgr.cert_job["run"]["results"][0]["result"] == "ok"


# ---------------------------------------------------------------- A full check waits for a run


@pytest.fixture
async def held_run(mgr, net, shelly_certs, monkeypatch):
    """A run for A and C that stops in the work on A until release is set: (task, release)."""
    await capable(mgr, net, A, C)
    entered, release = asyncio.Event(), asyncio.Event()
    real = manager_installs.Installs._create_certificate

    async def create(self, device_id, dev, job):
        entered.set()
        await release.wait()
        return await real(self, device_id, dev, job)

    monkeypatch.setattr(manager_installs.Installs, "_create_certificate", create)
    mgr.reserve_certificate_run([A, C], "u")
    task = asyncio.create_task(mgr.run_certificate_run())
    await entered.wait()
    yield task, release
    release.set()
    await asyncio.gather(task, return_exceptions=True)


def check_entries(mgr):
    """The log entries of checks."""
    return [e for e in mgr.events.entries if e["kind"] == "check"]


@pytest.mark.parametrize("trigger", ["button", "schedule", "ha_event"])
async def test_full_check_waits_for_the_end_of_a_run(mgr, held_run, monkeypatch, trigger):
    """A full check started during a run is reserved (a second one is refused) and waits with the
    phase "certificates"; the run sets up all its devices, then the check runs. Its duration
    does not count the wait."""
    run_task, release = held_run
    before = len(check_entries(mgr))
    order = []
    real_scan_all = mgr._scan_all

    async def scan_all():
        order.append((mgr.cert_job["finished"], mgr.progress["phase"]))
        return await real_scan_all()

    monkeypatch.setattr(mgr, "_scan_all", scan_all)
    if trigger == "button":
        mgr.reserve_check("all")
        check = asyncio.create_task(mgr.scan(user="alice"))
    elif trigger == "schedule":
        check = asyncio.create_task(mgr.scan(automatic=True))
    else:
        mgr.options = {**mgr.options, "ha_sensors": True}
        assert mgr.check_from_ha() is True
        check = mgr.ha_check
    await asyncio.sleep(0.3)
    assert mgr.checking and mgr.progress["phase"] == "certificates" and not mgr.lock.locked() and not order
    assert mgr.public_state()["progress"]["phase"] == "certificates"
    with pytest.raises(ShellyError):
        mgr.reserve_check("all")
    assert await mgr.scan(user="bob") is False
    release.set()
    assert await check is True
    assert run_task.done() and [r["result"] for r in mgr.cert_job["run"]["results"]] == ["ok", "ok"]
    assert order == [(True, "registry")] and not mgr.checking and mgr.cert_run_ended is None
    entries = check_entries(mgr)[before:]
    assert len(entries) == 1 and entries[0]["severity"] != "error"
    assert entries[0]["devices"] == len(mgr.devices)


async def test_check_reserved_just_before_a_turn_skips_no_device(mgr, net, shelly_certs):
    """Between the reservation of a check and the start of its task the run asks for its next
    device: the reservation alone is no reason to skip it; other certificate actions still
    see the check. A check that runs (lock taken) skips the device as before."""
    await capable(mgr, net, A, C)
    mgr.reserve_certificate_run([A, C], "u")
    mgr.reserve_check("all")
    assert mgr._run_blocker(A) is None and mgr.checking and mgr.cert_job is not None
    async with mgr.lock:
        assert mgr._run_blocker(A) == manager_core.BLOCKER_TEXTS[manager_core.BLOCK_SCANNING]
    await mgr.run_certificate_run()
    assert [r["result"] for r in mgr.cert_job["run"]["results"]] == ["ok", "ok"]
    assert await mgr.scan(user="alice") is True and not mgr.checking


async def test_check_cancelled_while_it_waits_releases_its_reservation(mgr, held_run):
    """A check cancelled during the wait (app stop) leaves no reservation, writes no log entry and
    does not touch the run; a new check can start afterwards."""
    run_task, release = held_run
    before = len(check_entries(mgr))
    mgr.reserve_check("all")
    check = asyncio.create_task(mgr.scan(user="alice"))
    await asyncio.sleep(0.02)
    assert mgr.progress["phase"] == "certificates"
    mgr.sensors_changed.clear()
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    assert not mgr.checking and mgr.progress is None and mgr.sensors_changed.is_set()
    assert len(check_entries(mgr)) == before and not run_task.done()
    release.set()
    await run_task
    assert [r["result"] for r in mgr.cert_job["run"]["results"]] == ["ok", "ok"]
    assert await mgr.scan(user="alice") is True


def test_cryptography_is_loaded_only_when_a_certificate_is_made():
    """No module of the app loads the package cryptography when it is imported (it takes
    several megabytes of memory); the first certificate does. In a Python of its own: this
    test module has loaded the package already."""
    app = Path(device_cert.__file__).parent
    modules = sorted(path.stem for path in app.glob("*.py"))
    assert {"main", "manager", "manager_installs", "web_ui"} <= set(modules)
    code = (
        "import importlib, sys\n"
        f"for name in {modules!r}: importlib.import_module(name)\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in ('cryptography', '_cffi_backend')))\n"
        "import device_cert\n"
        "device_cert.create('192.168.1.10')\n"
        "print('cryptography' in sys.modules)\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(app), os.environ.get("PYTHONPATH", "")])}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["[]", "True"]


@pytest.mark.parametrize(
    ("since", "uptime", "kept"),
    [
        (600, 60, False),  # started again after the removal, the certificate is still there
        (60, 600, True),  # running since before the removal: it applies at the next restart
        (60, 58, True),  # too close to tell (whole seconds)
        (600, None, True),  # the device reports no running time
        (600, TimeoutError(), True),
        (600, ShellyError("refused"), True),
    ],
)
async def test_check_drops_a_removal_the_restart_did_not_apply(mgr, net, monkeypatch, since, uptime, kept):
    """A certificate removed without a restart (field cert_removal): a check that reaches the
    device over HTTPS after it started again drops the record, so no later installation
    switches to http; otherwise it stays. The check itself succeeds either way."""
    await trusted_hall(mgr, net)
    asked = []

    async def link(_session, _gen, origin, _auth=None):
        asked.append(origin)
        if isinstance(uptime, Exception):
            raise uptime
        return {"uptime": uptime, "rssi": None, "restart_required": None}

    monkeypatch.setattr(shelly, "link_status", link)
    await mgr.check_device(B)
    assert asked == []  # nothing recorded: no further request
    hall = mgr.devices[B]
    hall["cert_removal"] = {"at": int(time.time()) - since, "sha256": hall["tls"]["sha256"]}
    result = await mgr.check_device(B)
    assert ("cert_removal" in hall) is kept and asked == [HALL_HTTPS]
    assert result["error"] is None and hall["status"] == manager_core.STATUS_CURRENT and hall["origin"] == HALL_HTTPS
