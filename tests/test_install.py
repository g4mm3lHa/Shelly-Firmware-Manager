"""Installation: target version verification, Gen2+ OTA WebSocket (ws, and wss with the
certificate pin of an https device), HTTP fallback, download diagnosis per device, check
after confirmed installations.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import asyncio
import hashlib
import json
import os
import time
from types import SimpleNamespace

import aiohttp
import data_paths
import device_tls
import download_server
import manager
import manager_core
import manager_installs
import pytest
import shelly
import shelly_cloud
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from conftest import OPTIONS, REAL_LINK_STATUS, A, B, C
from helpers import OtherShelly, store

REAL_DEVICE_INFO = shelly.device_info  # the real one: the net fixture replaces it in every test
REAL_TRIGGER_UPDATE = shelly.trigger_update  # the real one: some fixtures replace it
REAL_RESTART = shelly.restart  # the real one: the net fixture replaces it


def test_install_timing_constants():
    """Polling (devices without OTA events): first look after 30 s, every 10 s, early
    abort after 2 min without download, at most 5 min. OTA events: 60 s without
    progress (120 s with a weak Wi-Fi signal), 30 s for the restart, 90 s after it, polled
    every 5 s. Before the update command: 5 attempts within 60 s while the Shelly does not
    answer. Two-step update: the second pass must start within 3 min, usually within 2.5 min,
    and end within 5 min after its new download; it is expected from 2.2.0 on."""
    assert (manager_installs.INSTALL_FIRST_CHECK_S, manager_installs.INSTALL_POLL_S) == (30, 10)
    assert (manager_installs.INSTALL_NO_DOWNLOAD_S, manager_installs.INSTALL_WAIT_S) == (120, 300)
    assert (manager_installs.OTA_STALL_S, manager_installs.OTA_STALL_WEAK_S, manager_installs.OTA_RESTART_WAIT_S) == (60, 120, 30)
    assert (manager_installs.OTA_BOOT_WAIT_S, manager_installs.OTA_POLL_S) == (90, 5)
    assert (manager_installs.PRECHECK_ATTEMPTS, manager_installs.PRECHECK_WINDOW_S, manager_installs.WEAK_RSSI) == (5, 60, -80)
    assert (manager_installs.TWO_STEP_START_S, manager_installs.TWO_STEP_USUAL_S) == (180, 150)
    assert manager_installs.TWO_STEP_FINISH_S == 300
    assert manager_installs.TWO_STEP_VERSION == (2, 2, 0)


@pytest.fixture
def run_install(mgr, monkeypatch, quick_install):
    """Run Manager._install against a device answering with the given versions (None: no
    answer, e.g. while it restarts). served: the file was served to the device once (at the
    first poll); hook(version) is called before each answer after the pre-check."""
    monkeypatch.setattr(manager_installs, "INSTALL_NO_DOWNLOAD_S", 0.08)  # clearly before the upper limit

    async def run(old, target, answers, gen=2, served=False, hook=None):
        dev = {"name": "Kitchen", "gen": gen, "origin": "http://192.168.1.10", "mac": "AA", "file": "x.zip",
               "version": old, "pending_version": target, "pending_build": "b-old"}
        mgr.devices[A] = dev
        calls = []

        async def device_info(*_args, **_kwargs):
            if not calls:  # pre-check before the update command
                calls.append("pre")
                return {"mac": "AA", "build": "b-old", "version": old}
            calls.append("poll")
            if served and "x.zip" not in mgr.downloads:
                mgr.downloads["x.zip"] = {"served": {"192.168.1.10": 1}, "rejected": set()}
            version = answers[min(len(calls) - 2, len(answers) - 1)]
            if hook is not None:
                hook(version)
            if version is None:
                raise shelly.ShellyError("not reachable")
            return {"mac": "AA", "build": "b-old", "version": version}

        async def trigger(*_args):
            return None

        monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
        monkeypatch.setattr(shelly, "device_info", device_info)
        monkeypatch.setattr(shelly, "trigger_update", trigger)
        ok, diagnosis = await mgr._install(A, dev, "s")
        return ok, diagnosis, dev, calls.count("poll")

    return run


async def test_exact_target_version_is_success(run_install):
    ok, diagnosis, dev, _ = await run_install("1.4.0", "1.5.0", ["1.4.0", "1.5.0"], served=True)
    assert ok and diagnosis is None and dev["status"] == manager_core.STATUS_CURRENT


async def test_gen1_compares_the_version_number(run_install):
    ok, *_ = await run_install("20230101-000000/v1.13.0-gaaaa", "20230913-112003/v1.14.0-gcb84623",
                               ["20230913-112003/v1.14.0-gcb84623"], gen=1, served=True)
    assert ok


async def test_newer_version_is_unconfirmed_with_hint(run_install):
    """A newer version than the target is no longer reported as success."""
    ok, diagnosis, dev, polls = await run_install("1.4.0", "1.5.0", ["1.6.0"])
    assert not ok and dev["status"] == manager_core.STATUS_UNCLEAR
    assert "1.6.0" in diagnosis and "1.5.0" in diagnosis
    assert polls > 10  # no early abort: waits until the upper limit


async def test_old_version_without_download_aborts_after_no_download_limit(run_install):
    ok, diagnosis, dev, polls = await run_install("1.4.0", "1.5.0", ["1.4.0"])
    assert not ok and "never requested" in diagnosis
    assert 3 <= polls < 15  # stopped at INSTALL_NO_DOWNLOAD_S, well before INSTALL_WAIT_S


async def test_old_version_after_download_keeps_waiting(run_install):
    ok, diagnosis, _dev, polls = await run_install("1.4.0", "1.5.0", ["1.4.0"], served=True)
    assert not ok and "downloaded the firmware" in diagnosis and polls > 10


REAL_CHANNEL = shelly.OtaChannel  # conftest replaces it with a fake per test
REAL_TRIGGER = shelly.trigger_update  # the ota_install fixture replaces it


class FakeShelly:
    """Local Gen2 RPC WebSocket at /rpc with optional Digest auth (official format)."""

    def __init__(self, password=None, events=(), redirect=None, keep_open=False, blocked=None, ssl=None, refusal=None):
        """redirect: target URL the device redirects the WebSocket request to (None: no
        redirect). keep_open: after the events the WebSocket stays open until release
        is set (a device still running; closing it stands for the restart). blocked(frame)
        -> bool answers the frame with error code 429 before the password check (the
        sign-in block of firmware 2.0+). ssl: TLS context of the server (origin
        https://127.0.0.1:<port>, the channel uses wss). refusal: error object the device
        answers the update command with after the sign-in (None: accepted), or a list of
        them: one per update command, accepted once the list is used up (accepted counts
        the accepted commands)."""
        self.password, self.events, self.redirect, self.blocked = password, list(events), redirect, blocked
        self.refusal, self.accepted = refusal, 0
        self.ssl, self.requests = ssl, 0
        self.keep_open, self.release = keep_open, asyncio.Event()
        self.realm = "shellyplus1-aabbcc"
        self.frames = []

    def challenge(self):
        return {"auth_type": "digest", "nonce": "AAAA-nonce", "realm": self.realm, "algorithm": "SHA-256"}

    def valid(self, auth):
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
        ha1 = sha(f"admin:{self.realm}:{self.password}")
        expected = sha(f"{ha1}:{auth['nonce']}:{auth['nc']}:{auth['cnonce']}:auth:{sha('dummy_method:dummy_uri')}")
        return auth.get("response") == expected and auth.get("nc") == "00000001" and isinstance(auth.get("cnonce"), int)

    async def handler(self, request):
        self.requests += 1
        if self.redirect:
            raise web.HTTPFound(self.redirect)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            frame = json.loads(msg.data)
            self.frames.append(frame)
            if self.blocked is not None and self.blocked(frame):
                await ws.send_json({"id": frame["id"], "src": self.realm, "dst": frame["src"],
                                    "error": {"code": 429, "message": "Too many requests"}})
                continue
            if self.password and not (frame.get("auth") and self.valid(frame["auth"])):
                await ws.send_json({"id": frame["id"], "src": self.realm, "dst": frame["src"],
                                    "error": {"code": 401, "message": json.dumps(self.challenge())}})
                continue
            refusal = self.refusal
            if isinstance(refusal, list):
                refusal = refusal.pop(0) if refusal else None
            if refusal is not None:
                await ws.send_json({"id": frame["id"], "src": self.realm, "dst": frame["src"], "error": refusal})
                continue
            self.accepted += 1
            await ws.send_json({"id": frame["id"], "src": self.realm, "dst": frame["src"], "result": None})
            for event in self.events:
                await ws.send_json({"src": self.realm, "dst": frame["src"], "method": "NotifyEvent",
                                    "params": {"ts": 1.0, "events": [{"component": "sys", "ts": 1.0, **event}]}})
            if self.keep_open:
                await self.release.wait()
            await ws.close()
        return ws

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/rpc", self.handler)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server(ssl=self.ssl)
        self.origin = str(self.server.make_url("")).rstrip("/")
        return self

    async def __aexit__(self, *_exc):
        await self.server.close()


async def collect(channel):
    return [e async for e in channel.events()]


async def test_channel_sends_update_and_reads_ota_events():
    events = [{"event": "ota_begin", "msg": "Waiting for data"},
              {"event": "ota_progress", "msg": "Downloading", "progress_percent": 42},
              {"event": "ota_error", "msg": "Unexpected end of data"},
              {"event": "unrelated"}]
    async with FakeShelly(events=events) as dev, REAL_CHANNEL(dev.origin) as ch:
        assert await ch.update("http://192.168.1.2:8098/x.zip") is True
        got = await collect(ch)
    assert dev.frames[0]["method"] == "Shelly.Update" and dev.frames[0]["src"].startswith("sfm-")
    assert dev.frames[0]["params"] == {"url": "http://192.168.1.2:8098/x.zip"}
    assert [e["event"] for e in got] == ["ota_begin", "ota_progress", "ota_error"]
    assert got[1]["progress"] == 42 and got[2]["msg"] == "Unexpected end of data"


async def test_channel_digest_auth_with_stored_ha1():
    async with FakeShelly(password="pw-1") as dev:
        auth = shelly.DeviceAuth(gen=2, ha1=shelly.gen2_ha1(dev.realm, "pw-1"), realm=dev.realm)
        async with REAL_CHANNEL(dev.origin, auth) as ch:
            assert await ch.update("http://h/x.zip") is True
        assert dev.frames[1]["auth"]["username"] == "admin" and dev.frames[1]["auth"]["algorithm"] == "SHA-256"
        wrong = shelly.DeviceAuth(gen=2, ha1=shelly.gen2_ha1(dev.realm, "nope"), realm=dev.realm)
        async with REAL_CHANNEL(dev.origin, wrong) as ch:
            with pytest.raises(shelly.AuthError):
                await ch.update("http://h/x.zip")
        other = shelly.DeviceAuth(gen=2, ha1="0" * 64, realm="another-device")
        async with REAL_CHANNEL(dev.origin, other) as ch:
            with pytest.raises(shelly.ShellyError, match="another device ID"):
                await ch.update("http://h/x.zip")


@pytest.fixture
def short_block_wait(monkeypatch):
    """The wait after code 429 to a frame without credentials, shortened for the tests."""
    monkeypatch.setattr(shelly, "AUTH_BLOCK_WAIT_S", 0.01)


async def test_channel_429_to_the_unsigned_frame_waits_once(short_block_wait):
    """Code 429 to the first, unsigned frame: one wait, a new unsigned frame, then the
    signed one is accepted."""
    async with FakeShelly(password="pw-1", blocked=lambda frame: frame["id"] == 1) as dev:
        async with REAL_CHANNEL(dev.origin, shelly.DeviceAuth(gen=2, password="pw-1")) as ch:
            assert await ch.update("http://h/x.zip") is True
    assert [f["id"] for f in dev.frames] == [1, 2, 3] and ["auth" in f for f in dev.frames] == [False, False, True]


async def test_channel_429_after_the_wait_or_to_the_signed_frame_is_blocked(short_block_wait):
    """Code 429 still there after the wait, or to the signed frame: AuthBlockedError and no
    further frame; without credentials code 429 is an ordinary device error."""
    auth = shelly.DeviceAuth(gen=2, password="pw-1")
    async with FakeShelly(password="pw-1", blocked=lambda frame: "auth" not in frame) as dev:
        async with REAL_CHANNEL(dev.origin, auth) as ch:
            with pytest.raises(shelly.AuthBlockedError, match="temporarily blocks sign-ins"):
                await ch.update("http://h/x.zip")
    assert len(dev.frames) == 2 and not any("auth" in f for f in dev.frames)
    async with FakeShelly(password="pw-1", blocked=lambda frame: "auth" in frame) as dev:
        async with REAL_CHANNEL(dev.origin, auth) as ch:
            with pytest.raises(shelly.AuthBlockedError):
                await ch.update("http://h/x.zip")
    assert len(dev.frames) == 2 and "auth" in dev.frames[1]
    async with FakeShelly(blocked=lambda _frame: True) as dev, REAL_CHANNEL(dev.origin) as ch:
        with pytest.raises(shelly.ShellyError, match=r"^Device reports: Too many requests \(code 429\)$") as err:
            await ch.update("http://h/x.zip")
    assert not isinstance(err.value, shelly.AuthError) and len(dev.frames) == 1


class StubSocket:
    """WebSocket whose first frame is answered with the given error and whose second
    send fails (the connection ended)."""

    def __init__(self, error):
        self.error, self.sent = error, []

    async def send_json(self, frame):
        if self.sent:
            raise ConnectionResetError("Cannot write to closing transport")
        self.sent.append(frame)

    async def receive(self, timeout=None):
        return SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps({"id": 1, "error": self.error}))


@pytest.mark.parametrize("error", [
    {"code": 401, "message": json.dumps({"auth_type": "digest", "nonce": 7, "realm": "r", "algorithm": "SHA-256"})},
    {"code": 429, "message": "Too many requests"},
])
async def test_channel_retry_frame_that_cannot_be_sent_never_falls_back(short_block_wait, error):
    """The first frame was refused (not executed); the retry frame cannot be sent: a
    ShellyError (nothing installed), never ChannelUnavailable – that would send the
    update command over HTTP."""
    channel = REAL_CHANNEL("http://127.0.0.1:9", shelly.DeviceAuth(gen=2, password="pw-1"))
    channel.ws = StubSocket(error)
    with pytest.raises(shelly.ShellyError, match="^Connection to the Shelly lost before the update command – "
                                                 "nothing was installed$"):
        await channel.update("http://h/x.zip")
    assert len(channel.ws.sent) == 1


def test_ws_auth_refuses_downgrades():
    auth = shelly.DeviceAuth(gen=2, password="x")
    for challenge in ({"auth_type": "basic", "realm": "r", "nonce": "n"},
                      {"auth_type": "digest", "realm": "r", "nonce": "n", "algorithm": "MD5"},
                      {"auth_type": "digest", "realm": "", "nonce": "n"}, "not a dict"):
        with pytest.raises(shelly.ShellyError):
            auth.ws_auth(challenge)


async def test_channel_refuses_redirects():
    async with FakeShelly(redirect="http://203.0.113.1/rpc") as dev:
        with pytest.raises(shelly.ShellyError, match="redirect") as err:
            async with REAL_CHANNEL(dev.origin):
                pass
    assert not isinstance(err.value, shelly.HttpsRequiredError)


async def test_channel_names_a_redirect_to_https():
    """A WebSocket redirect to HTTPS is refused as HttpsRequiredError; its target is not in the text."""
    async with FakeShelly(redirect="https://192.168.1.10/rpc") as dev:
        with pytest.raises(shelly.HttpsRequiredError) as err:
            async with REAL_CHANNEL(dev.origin):
                pass
    assert str(err.value) == shelly.HTTPS_REQUIRED and "192.168.1.10" not in str(err.value)


@pytest.fixture
def device_certificate(make_certificate):
    """The certificate the HTTPS test device presents."""
    return make_certificate("shellyplus1-aabbcc")


class FloodingShelly:
    """Local WebSocket at /rpc that never answers a frame: it sends the given frames over
    and over (binary data or text that is no JSON object) until the client leaves."""

    def __init__(self, frames):
        """frames: bytes are sent as binary frames, str as text frames."""
        self.frames = frames

    async def handler(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        try:
            while not ws.closed:
                for frame in self.frames:
                    await (ws.send_bytes(frame) if isinstance(frame, bytes) else ws.send_str(frame))
                await asyncio.sleep(0.001)
        except (ConnectionError, RuntimeError):
            pass  # the client closed the connection
        return ws

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/rpc", self.handler)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.origin = str(self.server.make_url("")).rstrip("/")
        return self

    async def __aexit__(self, *_exc):
        await self.server.close()


def test_channel_limits_lie_above_the_install_deadlines():
    """OTA WebSocket: opening takes at most as long as one device request; the wait for the
    next frame of an open channel is longer than every deadline the installation applies
    to a silent device, so it never ends a running installation."""
    assert shelly.OTA_WS_OPEN_S == shelly.DEVICE_TIMEOUT.total
    assert shelly.OTA_WS_IDLE_S > max(
        manager_installs.OTA_STALL_WEAK_S,
        manager_installs.INSTALL_NO_DOWNLOAD_S,
        manager_installs.OTA_RESTART_WAIT_S + manager_installs.OTA_BOOT_WAIT_S,
        manager_installs.TWO_STEP_START_S,
    )


async def test_channel_open_ends_when_the_upgrade_is_never_answered(monkeypatch):
    """OTA WebSocket: a device that accepts the connection but never answers the upgrade
    request ends the opening with TimeoutError after OTA_WS_OPEN_S (the caller then sends
    the update command over HTTP)."""
    monkeypatch.setattr(shelly, "OTA_WS_OPEN_S", 0.2)
    held = []

    async def silent(reader, writer):
        held.append(writer)
        await reader.read(65536)  # the upgrade request; no answer follows

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with REAL_CHANNEL(f"http://127.0.0.1:{port}"):
                pass
        assert time.monotonic() - started < 2
    finally:
        for writer in held:
            writer.close()
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("frames", [[b"\x00" * 512], ["not json", "[1, 2]", "{"]], ids=["binary", "no-object"])
async def test_channel_flood_without_answer_ends_in_time(monkeypatch, frames):
    """OTA WebSocket: a device that floods frames without a JSON object never answers the
    update command: update() gives up after OTA_WS_ANSWER_S for the whole wait (None: the
    update may run), and the event reader ends with TimeoutError after OTA_WS_IDLE_S."""
    monkeypatch.setattr(shelly, "OTA_WS_ANSWER_S", 0.3)
    monkeypatch.setattr(shelly, "OTA_WS_IDLE_S", 0.3)
    async with FloodingShelly(frames) as dev, REAL_CHANNEL(dev.origin) as ch:
        started = time.monotonic()
        assert await ch.update("http://192.168.1.2:8098/x.zip") is None
        with pytest.raises(TimeoutError):
            await collect(ch)
        assert time.monotonic() - started < 3


@pytest.mark.parametrize("value", ["1e999", "-1e999", "NaN", "Infinity"])
def test_progress_that_is_not_finite_is_no_percentage(value):
    """OTA WebSocket: a progress_percent that is not a finite number (NaN, 1e999) gives an
    event without a percentage instead of an error."""
    frame = shelly.parse_json(
        '{"method": "NotifyEvent", "params": {"events": [{"component": "sys", "event": "ota_progress", '
        f'"progress_percent": {value}}}]}}}}'
    )
    assert shelly._ota_events(frame) == [{"event": "ota_progress", "msg": "", "progress": None}]
    huge = {"method": "NotifyEvent", "params": {"events": [
        {"component": "sys", "event": "ota_progress", "progress_percent": 10**400}]}}
    assert shelly._ota_events(huge)[0]["progress"] == 100


async def test_channel_over_wss_with_the_pin(device_certificate):
    """An https origin: the channel uses wss://<host>:<port>/rpc with the pinned
    self-signed certificate; update, Digest auth and OTA events work as over ws."""
    events = [{"event": "ota_progress", "msg": "Downloading", "progress_percent": 42}]
    async with FakeShelly(password="pw-1", events=events, ssl=device_certificate.server_context()) as dev:
        device_tls.set_pins({dev.origin: device_certificate.sha256})
        channel = REAL_CHANNEL(dev.origin, shelly.DeviceAuth(gen=2, password="pw-1"))
        assert channel.url == "wss://" + dev.origin.removeprefix("https://") + "/rpc"
        assert channel.ssl is device_tls.pin_for(dev.origin)
        async with channel as ch:
            assert await ch.update("http://h/x.zip") is True
            got = await collect(ch)
    assert [e["event"] for e in got] == ["ota_progress"] and got[0]["progress"] == 42
    assert dev.frames[1]["auth"]["username"] == "admin"


async def test_channel_over_wss_with_another_certificate(device_certificate, make_certificate):
    """Another certificate than the pinned one: CertificateChangedError (with the
    presented SHA-256) from opening the channel; no WebSocket request reaches the device."""
    other = make_certificate("shellyplus1-other")
    async with FakeShelly(ssl=device_certificate.server_context()) as dev:
        device_tls.set_pins({dev.origin: other.sha256})
        with pytest.raises(shelly.CertificateChangedError) as err:
            async with REAL_CHANNEL(dev.origin):
                pass
    assert str(err.value) == shelly.CERT_CHANGED and err.value.presented == device_certificate.sha256
    assert dev.requests == 0 and dev.frames == []


async def test_channel_over_wss_without_a_pin_fails_early(device_certificate):
    """No pin for the https origin: CertificateUntrustedError from the constructor,
    nothing is opened; an origin of another scheme is an invalid address."""
    async with FakeShelly(ssl=device_certificate.server_context()) as dev:
        with pytest.raises(shelly.CertificateUntrustedError, match="not trusted yet"):
            REAL_CHANNEL(dev.origin)
    assert dev.requests == 0
    for origin in ("ftp://192.168.1.10", "192.168.1.10", "https://"):
        with pytest.raises(shelly.ShellyError, match="^Invalid device address$"):
            REAL_CHANNEL(origin)
    assert REAL_CHANNEL("http://192.168.1.10:80").ssl is True


@pytest.mark.parametrize("target", ["https://192.168.1.10/rpc", "http://203.0.113.1/rpc"])
async def test_channel_over_wss_refuses_redirects(device_certificate, target):
    """Over wss a redirect is refused as over ws, also one to HTTPS (no
    HttpsRequiredError: the channel is on HTTPS already); the target is not in the text."""
    async with FakeShelly(redirect=target, ssl=device_certificate.server_context()) as dev:
        device_tls.set_pins({dev.origin: device_certificate.sha256})
        with pytest.raises(shelly.ShellyError, match="redirect") as err:
            async with REAL_CHANNEL(dev.origin):
                pass
    assert type(err.value) is shelly.ShellyError and "192.168.1.10" not in str(err.value)
    assert dev.requests == 1


def install_device(m, gen=2, old="1.4.0", target="1.5.0"):
    """A ready device A for Manager._install (installed version old, update to target)."""
    dev = {"name": "Kitchen", "gen": gen, "origin": "http://192.168.1.10", "mac": "AA", "file": "x.zip",
           "version": old, "pending_version": target, "pending_build": "b-old", "status": manager_core.STATUS_READY}
    m.devices[A] = dev
    return dev


@pytest.fixture
def ota_install(monkeypatch):
    """Installs with the device WebSocket: polling slow enough for the OTA events to
    arrive (50 ms), generous limits, and a device that keeps reporting the old version."""
    monkeypatch.setattr(manager_installs, "INSTALL_FIRST_CHECK_S", 0.05)
    monkeypatch.setattr(manager_installs, "INSTALL_POLL_S", 0.05)
    monkeypatch.setattr(manager_installs, "INSTALL_NO_DOWNLOAD_S", 5)
    monkeypatch.setattr(manager_installs, "INSTALL_WAIT_S", 10)
    monkeypatch.setattr(manager_installs, "OTA_TICK_S", 0.01)
    monkeypatch.setattr(manager_installs, "OTA_POLL_S", 0.02)
    monkeypatch.setattr(manager_installs, "OTA_STALL_S", 0.3)
    monkeypatch.setattr(manager_installs, "OTA_RESTART_WAIT_S", 0.3)
    monkeypatch.setattr(manager_installs, "OTA_BOOT_WAIT_S", 0.3)
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 0.4)
    monkeypatch.setattr(manager_installs, "TWO_STEP_USUAL_S", 0.3)
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 0.6)
    monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
    calls = {"http": 0}

    async def device_info(*_args, **_kwargs):
        return {"mac": "AA", "build": "b-old", "version": "1.4.0"}

    async def trigger(*_args):
        calls["http"] += 1

    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "trigger_update", trigger)
    return calls


async def test_ota_error_ends_installation_at_once(mgr, ota_install, monkeypatch):
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 10},
              {"event": "ota_error", "msg": "Connection error: -14"}]
    async with FakeShelly(events=events) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        started = time.monotonic()
        with pytest.raises(shelly.OtaError, match="Connection error: -14"):
            await mgr._install(A, dev, "s")
        assert time.monotonic() - started < 2  # not the 3-minute early stop
    assert ota_install["http"] == 0 and "ota_progress" not in dev


async def test_ota_error_marks_install_failed(mgr, ota_install, monkeypatch):
    async with FakeShelly(events=[{"event": "ota_error", "msg": "Bad url"}]) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        dev["sha256"] = "s"
        monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
        assert await mgr.install(A, "s", "u") is False
    assert dev["status"] == manager_core.STATUS_ERROR and "Bad url" in dev["message"]
    assert mgr.events.entries[-1]["event"] == "failed"


NOT_COMMITTED = {"code": -109, "message": "Not committed"}  # refusal of the update command until a restart


@pytest.mark.parametrize(("refusal", "text"), [
    ({"code": -109, "message": "Failed precondition"}, "Device reports: Failed precondition (code -109)"),
    ({"code": -103, "message": "Invalid argument"}, "Device reports: Invalid argument (code -103)"),
])
async def test_refused_update_command_over_the_websocket(mgr, ota_install, monkeypatch, refusal, text):
    """A refusal of the update command other than "Not committed" (another message of code
    -109, another code) keeps the device's answer, fails and is kept for the retry like any
    refused installation: never sent again, no restart, nothing sent over HTTP."""
    restarts = []

    async def restart(*_args):
        restarts.append(1)

    monkeypatch.setattr(shelly, "restart", restart)
    async with FakeShelly(refusal=refusal) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        dev["sha256"] = "s"
        monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
        assert await mgr.install(A, "s", "u") is False
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] == text and dev["install_failed"] is True
    assert mgr.events.entries[-1]["event"] == "failed" and mgr.events.entries[-1]["detail"] == text
    assert "not_committed" not in mgr.events.entries[-1]
    assert len(fake.frames) == 1 and ota_install["http"] == 0 and restarts == []


# ---- "Not committed" (code -109): one restart, then the update command once more


@pytest.fixture
def uncommitted(monkeypatch, ota_install):
    """ota_install with short restart timings (the fake device never goes down; its running
    time tells the restart); state["restarts"] counts the restart commands, state["link"]
    is the answer of link_status before a restart and state["after"] after it (running time
    0: restarted), state["back"] False: no answer after the restart."""
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.05)
    monkeypatch.setattr(manager_installs, "RESTART_UPTIME_MARGIN_S", -1)  # uptime 0 after the restart: restarted
    state = {"restarts": 0, "link": {"uptime": 3600, "rssi": None}, "after": {"uptime": 0, "rssi": None}, "back": True}

    async def restart(*_args):
        state["restarts"] += 1

    async def link(*_args, **_kwargs):
        return state["after"] if state["restarts"] else state["link"]

    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly, "link_status", link)
    return state


async def run_uncommitted(mgr, monkeypatch, state, refusals, downgrade=False, reports=()):
    """Install (or downgrade to 1.3.0) the ready device A through the whole path against a
    FakeShelly that answers the update commands with refusals (then accepts and reports the
    target version; reports: other fields of the answers after an accepted command). Returns
    (ok, dev, fake, last log entry)."""
    async with FakeShelly(refusal=list(refusals), events=DONE) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        dev["sha256"], dev["build"] = "s", "b-old"

        async def device_info(*_args, **_kwargs):
            if not state["back"] and state["restarts"]:
                raise TimeoutError
            version = dev["pending_version"] if fake.accepted else "1.4.0"
            return {"mac": "AA", "build": "b-old", "version": version, **(dict(reports) if fake.accepted else {})}

        monkeypatch.setattr(shelly, "device_info", device_info)
        monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
        if downgrade:
            older = {"name": "old.zip", "sha256": "s", "size": 1, "version": "1.3.0"}
            monkeypatch.setattr(mgr, "downgrade_match", lambda *_a: older)
            monkeypatch.setattr(mgr, "downgrade_blocker", lambda *_a: None)
        ok = await mgr.install(A, "s", "u", downgrade=downgrade)
    return ok, dev, fake, mgr.events.entries[-1]


@pytest.mark.parametrize("downgrade", [False, True])
async def test_not_committed_restarts_and_sends_once_more(mgr, monkeypatch, uncommitted, downgrade):
    """Update and downgrade refused with "Not committed": step "restart", the device is
    back, the command is sent once more and accepted – installed, the log notes the restart
    (not_committed, apart from restart_required and restarted). Nothing over HTTP."""
    steps, real_set_step = [], mgr._set_step

    def set_step(device_id, step, *args, **kwargs):
        steps.append(step)
        real_set_step(device_id, step, *args, **kwargs)

    monkeypatch.setattr(mgr, "_set_step", set_step)
    ok, dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED], downgrade)
    assert ok and uncommitted["restarts"] == 1 and len(fake.frames) == 2 and fake.accepted == 1
    assert entry["event"] == "confirmed" and entry["not_committed"] is True
    assert "restart_required" not in entry and "restarted" not in entry and entry.get("downgrade", False) is downgrade
    assert steps.index("restart") < steps.index("install") and dev["version"] == ("1.3.0" if downgrade else "1.5.0")


@pytest.mark.parametrize("downgrade", [False, True])
async def test_not_committed_sends_the_same_url_once_more(mgr, monkeypatch, uncommitted, downgrade):
    """Install, "Not committed": the command sent once more after the restart is the same
    Shelly.Update with the same params.url as the first (the file of the approved version,
    for a downgrade too), over the real OTA channel."""
    ok, _dev, fake, _entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED], downgrade)
    first, again = fake.frames
    assert ok and first["method"] == again["method"] == "Shelly.Update"
    assert again["params"]["url"] == first["params"]["url"] and first["params"]["url"].startswith("http://")
    assert again["params"] == first["params"]


async def test_not_committed_device_not_back_installs_nothing(mgr, monkeypatch, uncommitted):
    """The device does not answer within the limit after the restart: no second command,
    the installation fails, the log notes the restart (not_committed)."""
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.05)
    uncommitted["back"] = False
    ok, dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 1 and fake.accepted == 0
    assert entry["event"] == "failed" and entry["not_committed"] is True
    assert "did not answer within 2 minutes" in entry["detail"] and dev["status"] == manager_core.STATUS_ERROR


@pytest.mark.parametrize("downgrade", [False, True])
async def test_not_committed_twice_is_an_error(mgr, monkeypatch, uncommitted, downgrade):
    """Refused with "Not committed" again after the restart: one restart and two commands
    only, then the error (an installation: RESTART_BEFORE_UPDATE, kept for Restart &
    install; a downgrade: the device's answer); the log notes the restart."""
    ok, dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED] * 3, downgrade)
    text = "Device reports: Not committed (code -109)" if downgrade else manager_installs.RESTART_BEFORE_UPDATE
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 2 and fake.accepted == 0
    assert entry["event"] == "failed" and entry["detail"] == text and entry["not_committed"] is True
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] == text


async def test_not_committed_another_refusal_after_the_restart(mgr, monkeypatch, uncommitted):
    """Another refusal of the second command is an error with the device's answer: never a
    third command."""
    refusals = [NOT_COMMITTED, {"code": -103, "message": "Invalid argument"}]
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, refusals)
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 2
    assert entry["detail"] == "Device reports: Invalid argument (code -103)" and entry["not_committed"] is True


async def test_not_committed_unconfirmed_is_logged(mgr, monkeypatch, uncommitted):
    """The second command is accepted but another Shelly (another generation) answers at the
    address afterwards: unconfirmed, and the log notes the restart (not_committed) there too."""
    ok, dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED], reports={"gen": 1})
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 2 and fake.accepted == 1
    assert entry["event"] == "unconfirmed" and entry["not_committed"] is True
    assert dev["status"] == manager_core.STATUS_UNCLEAR


@pytest.mark.parametrize("refusal", [aiohttp.ConnectionTimeoutError(), shelly.AuthError("The Shelly rejected the password")])
async def test_not_committed_restart_command_fails(mgr, monkeypatch, uncommitted, refusal):
    """The restart command did not leave (no connection made in time) or the device refused it
    (refused sign-in): no second update command, the installation fails with that error, and
    no restart is logged (none was sent)."""
    async def restart(*_args):
        uncommitted["restarts"] += 1
        raise refusal

    monkeypatch.setattr(shelly, "restart", restart)
    ok, dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 1 and fake.accepted == 0
    assert entry["event"] == "failed" and "not_committed" not in entry
    assert entry["detail"] == (str(refusal) or type(refusal).__name__) and dev["status"] == manager_core.STATUS_ERROR


@pytest.mark.parametrize("lost", [TimeoutError(), aiohttp.ServerDisconnectedError()])
async def test_not_committed_restart_command_without_an_answer(mgr, monkeypatch, uncommitted, lost):
    """The restart command got no answer (time-out, connection lost after sending): it may have
    reached the device, so the installation counts it as sent, waits for the device and sends
    the update command once more – installed, the log notes the restart."""
    async def restart(*_args):
        uncommitted["restarts"] += 1
        raise lost

    monkeypatch.setattr(shelly, "restart", restart)
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    assert ok and uncommitted["restarts"] == 1 and len(fake.frames) == 2 and fake.accepted == 1
    assert entry["event"] == "confirmed" and entry["not_committed"] is True


async def test_not_committed_restart_seen_late(mgr, monkeypatch, uncommitted, caplog):
    """The wait after the restart for "Not committed" did not see it (the device kept answering
    with its old running time): the running time is read on until the restart shows, then the
    command is sent once more – installed."""
    caplog.set_level("INFO")
    reads = []

    async def link(*_args, **_kwargs):
        if not uncommitted["restarts"]:
            return uncommitted["link"]
        reads.append(1)
        return {"uptime": 3600 if len(reads) < 4 else 0, "rssi": None}

    async def unseen(*_args):
        return False  # the wait itself never sees the restart

    monkeypatch.setattr(shelly, "link_status", link)
    monkeypatch.setattr(mgr, "_restarted_since", unseen)
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    assert ok and len(fake.frames) == 2 and fake.accepted == 1 and entry["not_committed"] is True
    assert len(reads) >= 4 and "the restart before the update command happened now" in caplog.text


@pytest.mark.parametrize("uptime", [3600, None])
async def test_not_committed_restart_never_seen(mgr, monkeypatch, uncommitted, uptime):
    """The restart for "Not committed" never shows in the running time within RESTART_WAIT_S:
    RESTART_BEFORE_UPDATE, no second command (the device would refuse it again). A device that
    reports no running time cannot tell: the command is sent once more as before."""
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.2)
    uncommitted["after"] = {"uptime": uptime, "rssi": None}

    async def unseen(*_args):
        return False

    monkeypatch.setattr(mgr, "_restarted_since", unseen)
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    if uptime is None:
        assert ok and len(fake.frames) == 2
        return
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 1 and fake.accepted == 0
    assert entry["detail"] == manager_installs.RESTART_BEFORE_UPDATE and entry["not_committed"] is True


DIGEST_CHALLENGE = 'Digest qop="auth", realm="shelly-A", nonce="1700000000", algorithm=SHA-256'


class RestartingShelly:
    """The HTTP side of the protected Gen2+ Shelly A for a restart before the update command,
    reached through the real transport (shelly._exchange): /shelly answers its identity with
    the build it runs; POST /rpc asks for a Digest sign-in like the real devices and accepts
    any signed Shelly.Reboot and Shelly.GetStatus (sys.restart_required: pending before the
    reboot). After the reboot it runs build_after, answers its first blocked signed requests
    with HTTP 429 and refuses every sign-in from the refuse_after-th signed request on (None:
    never). requests: (path or RPC method, signed)."""

    def __init__(self, build_after="b-old", refuse_after=None, pending=False, blocked=0):
        self.build, self.build_after, self.refuse_after, self.pending = "b-old", build_after, refuse_after, pending
        self.blocked = blocked  # signed requests after the reboot answered 429 (sign-ins blocked for a moment)
        self.rebooted, self.signed_after = False, 0
        self.requests = []

    async def handle(self, request):
        if request.path == "/shelly":
            self.requests.append(("/shelly", False))
            return web.json_response({**OWN_INFO, "fw_id": self.build})
        method = (await request.json())["method"]
        signed = "Authorization" in request.headers
        self.requests.append((method, signed))
        if signed and self.rebooted:
            self.signed_after += 1
            if self.blocked:
                self.blocked -= 1
                return web.Response(status=429)
        refused = self.refuse_after is not None and self.rebooted and self.signed_after > self.refuse_after
        if not signed or refused:
            return web.Response(status=401, headers={"WWW-Authenticate": DIGEST_CHALLENGE})
        if method == "Shelly.Reboot":
            self.rebooted, self.build = True, self.build_after
            return web.json_response({"id": 1, "result": None})
        sys_status = {"uptime": 0 if self.rebooted else 5000, "restart_required": self.pending and not self.rebooted}
        return web.json_response({"id": 1, "result": {"sys": sys_status, "wifi": {"status": "got ip", "rssi": -60}}})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.origin = str(self.server.make_url("")).rstrip("/")
        return self

    async def __aexit__(self, *_exc):
        await self.server.close()


async def run_restarting(mgr, monkeypatch, device, cause):
    """Install the protected device A (stored password) over the real transport: the HTTP
    side is device (RestartingShelly), the update command goes to a FakeShelly WebSocket with
    the same password. cause "not_committed": the first command is refused with
    NOT_COMMITTED; "restart_required": the link read of the pre-check reports a pending
    restart. Returns (ok, fake, last log entry)."""
    dev = protected_device(mgr, monkeypatch)
    dev["sha256"] = "s"
    monkeypatch.setattr(shelly, "restart", REAL_RESTART)
    monkeypatch.setattr(shelly, "link_status", REAL_LINK_STATUS)
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.1)
    monkeypatch.setattr(manager_installs, "RESTART_UPTIME_MARGIN_S", -1)  # uptime 0 after the reboot: restarted
    monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
    device.pending = cause == "restart_required"
    refusals = [NOT_COMMITTED] if cause == "not_committed" else []
    async with aiohttp.ClientSession() as session, device, FakeShelly(password="secret-pw", refusal=refusals) as fake:
        fake.realm = "shelly-A"
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        mgr.session = session
        dev["origin"] = device.origin
        ok = await mgr.install(A, "s", "u")
    return ok, fake, mgr.events.entries[-1]


@pytest.mark.parametrize("cause", ["not_committed", "restart_required"])
async def test_build_changed_after_a_restart_sends_no_command(mgr, monkeypatch, ota_install, cause):
    """The device runs another build after the restart before the update command (e.g. an
    uncommitted image rolled back): the pre-check after the restart stops the installation
    with "changed since the check" – no further update command."""
    device = RestartingShelly(build_after="b-rolled-back")
    ok, fake, entry = await run_restarting(mgr, monkeypatch, device, cause)
    assert not ok and entry["event"] == "failed" and "changed since the check" in entry["detail"]
    assert entry[cause] is True and device.rebooted
    commands = [frame for frame in fake.frames if "auth" in frame]  # signed Shelly.Update (after the challenge)
    assert len(commands) == (1 if cause == "not_committed" else 0) and fake.accepted == 0


@pytest.mark.parametrize("cause", ["not_committed", "restart_required"])
async def test_sign_in_block_while_waiting_after_a_restart(mgr, monkeypatch, ota_install, cause):
    """The device answers the signed reads of the wait after the restart with 429 (its table of
    open sign-ins is full for a moment): not a refused password – the wait goes on, and the
    installation goes on once the device lets the reads in again (the update command is
    accepted; this fake serves no firmware, so the result itself stays unconfirmed)."""
    device = RestartingShelly(blocked=2)
    _ok, fake, entry = await run_restarting(mgr, monkeypatch, device, cause)
    assert entry["event"] != "failed" and entry[cause] is True and device.rebooted and not device.blocked
    assert fake.accepted == 1  # the update command was sent after the wait


@pytest.mark.parametrize("cause", ["not_committed", "restart_required"])
@pytest.mark.parametrize("refuse_after", [0, 1])
async def test_sign_in_refused_after_a_restart_sends_no_command(mgr, monkeypatch, ota_install, cause, refuse_after):
    """The device refuses the stored password after the restart before the update command –
    in the wait for it (refuse_after 0) or at the link read after it (1): the installation
    stops, no signed request follows the refused one and Shelly.Update is not sent again."""
    device = RestartingShelly(refuse_after=refuse_after)
    ok, fake, entry = await run_restarting(mgr, monkeypatch, device, cause)
    assert not ok and entry["event"] == "failed" and entry[cause] is True and device.rebooted
    commands = [frame for frame in fake.frames if "auth" in frame]  # signed Shelly.Update (after the challenge)
    assert len(commands) == (1 if cause == "not_committed" else 0) and fake.accepted == 0
    assert entry["detail"] == "The Shelly rejected the password"  # the device's answer, also when kept from the wait
    after = device.requests[device.requests.index(("Shelly.Reboot", True)) + 1:]
    assert sum(is_signed for _what, is_signed in after) == refuse_after + 1  # the last one was refused


async def test_not_committed_after_a_pending_restart(mgr, monkeypatch, uncommitted):
    """The installation already restarted the device (sys.restart_required at the
    pre-check): "Not committed" then restarts nothing more – the error as before, one
    restart and one command only, logged as restart_required."""
    uncommitted["link"] = {"uptime": 3600, "rssi": None, "restart_required": True}
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED])
    assert not ok and uncommitted["restarts"] == 1 and len(fake.frames) == 1
    assert entry["detail"] == manager_installs.RESTART_BEFORE_UPDATE and entry["restart_required"] is True
    assert "not_committed" not in entry


async def test_not_committed_after_restart_and_install(mgr, monkeypatch, uncommitted):
    """Restart & install (restarted before the installation): "Not committed" restarts
    nothing more – RESTART_BEFORE_UPDATE, one command only."""
    async with FakeShelly(refusal=[NOT_COMMITTED]) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        with pytest.raises(shelly.ShellyError) as err:
            await mgr._install(A, dev, "s", restart_first=True)
    assert str(err.value) == manager_installs.RESTART_BEFORE_UPDATE
    assert uncommitted["restarts"] == 1 and len(fake.frames) == 1 and not mgr.install_steps[A]["not_committed"]


async def test_not_committed_over_http(mgr, uncommitted, monkeypatch):
    """The same refusal over HTTP (the device WebSocket is not usable), through the real
    transport: one restart, the command once more, refused again – the installation fails
    with the text that asks for Restart & install."""
    commands = []

    async def rpc(_request):
        commands.append(1)
        return web.json_response({"id": 1, "error": NOT_COMMITTED})

    app = web.Application()
    app.router.add_post("/rpc", rpc)
    monkeypatch.setattr(shelly, "trigger_update", REAL_TRIGGER)
    async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        origin = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(origin, *a))  # GET /rpc: no WebSocket
        monkeypatch.setattr(mgr, "session", session)
        dev = install_device(mgr)
        dev["origin"] = origin
        with pytest.raises(shelly.ShellyError) as err:
            await mgr._install(A, dev, "s")
    assert str(err.value) == manager_installs.RESTART_BEFORE_UPDATE
    assert uncommitted["restarts"] == 1 and len(commands) == 2 and mgr.install_steps[A]["not_committed"] is True


async def test_not_committed_gen1_untouched(mgr, uncommitted, monkeypatch):
    """Gen1 never restarts for a refusal of the update command: the device's answer."""
    async def trigger(*_args):
        raise shelly.DeviceError("Device reports: Not committed (code -109)", -109, "Not committed")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    dev = install_device(mgr, gen=1)
    with pytest.raises(shelly.DeviceError):
        await mgr._install(A, dev, "s")
    assert uncommitted["restarts"] == 0


async def test_progress_is_shown_and_success_confirmed(mgr, ota_install, monkeypatch):
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 55}]
    async with FakeShelly(events=events) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        seen = []

        async def device_info(*_args, **_kwargs):
            seen.append((dev.get("ota_progress"), dev.get("message")))
            version = "1.5.0" if len(seen) > 3 else "1.4.0"
            return {"mac": "AA", "build": "b-old", "version": version}

        monkeypatch.setattr(shelly, "device_info", device_info)
        assert await mgr._install(A, dev, "s") == (True, None)
    assert (55, "The Shelly is downloading the firmware: 55 %") in seen
    assert dev["status"] == manager_core.STATUS_CURRENT and "ota_progress" not in dev


async def test_install_over_wss_with_the_pin(mgr, ota_install, monkeypatch, device_certificate):
    """An installation through the manager's WebSocket path over wss with the pinned
    certificate: progress shown, success confirmed, no HTTP fallback."""
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 55}]
    async with FakeShelly(events=events, ssl=device_certificate.server_context()) as fake:
        device_tls.set_pins({fake.origin: device_certificate.sha256})
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr)
        seen = []

        async def device_info(*_args, **_kwargs):
            seen.append(dev.get("ota_progress"))
            return {"mac": "AA", "build": "b-old", "version": "1.5.0" if len(seen) > 3 else "1.4.0"}

        monkeypatch.setattr(shelly, "device_info", device_info)
        assert await mgr._install(A, dev, "s") == (True, None)
    assert 55 in seen and fake.frames[0]["method"] == "Shelly.Update"
    assert ota_install["http"] == 0 and dev["status"] == manager_core.STATUS_CURRENT


DONE = [{"event": "ota_progress", "msg": "", "progress_percent": 100}, {"event": "ota_success", "msg": ""}]


async def ota_run(mgr, monkeypatch, events, versions, keep_open=False, old="1.4.0", target="1.5.0", **options):
    """Install over FakeShelly; after the pre-check device_info answers from versions
    (None: no answer, the last entry repeats). Options: hook(version) is called before each
    answer after the pre-check; full=True runs the whole path (Manager.install: status, log);
    step_target is stored on the device. Returns (result or exception, device, phases seen)."""
    hook, full = options.get("hook"), options.get("full", False)
    async with FakeShelly(events=events, keep_open=keep_open) as fake:
        monkeypatch.setattr(shelly, "OtaChannel", lambda _origin, *a: REAL_CHANNEL(fake.origin, *a))
        dev = install_device(mgr, old=old, target=target)
        if "step_target" in options:
            dev["step_target"] = options["step_target"]
        answers, phases = [old, *versions], []  # first: the pre-check of the installation

        async def device_info(*_args, **_kwargs):
            phases.append(dev.get("ota_phase"))
            version = answers.pop(0) if len(answers) > 1 else answers[0]
            if hook is not None and len(phases) > 1:
                hook(version)
            if version is None:
                raise shelly.ShellyError("not reachable")
            return {"mac": "AA", "build": "b-old", "version": version}

        monkeypatch.setattr(shelly, "device_info", device_info)
        try:
            if full:
                dev["sha256"] = "s"
                monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
                result = await mgr.install(A, "s", "u")
            else:
                mgr.installing.add(A)  # as Manager.install does around it
                result = await mgr._install(A, dev, "s")
        except shelly.ShellyError as err:
            result = err
        finally:
            mgr.installing.discard(A)
        fake.release.set()
    return result, dev, phases


async def test_ota_success_restart_and_new_version(mgr, ota_install, monkeypatch):
    """100 % / ota_success, the WebSocket closes (restart): "Restarting", then the
    new version is confirmed; no polling limit of the fallback is involved."""
    result, dev, phases = await ota_run(mgr, monkeypatch, DONE, [None, "1.5.0"])
    assert result == (True, None) and dev["status"] == manager_core.STATUS_CURRENT
    assert "restarting" in phases and "ota_phase" not in dev and ota_install["http"] == 0


async def test_ota_old_version_after_restart_is_an_error(mgr, ota_install, monkeypatch):
    """No sign of a two-step update (offer, device steps, crossing 2.2.0): an error at once."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 5)
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, ["1.4.0"])
    assert isinstance(result, shelly.ShellyError) and "still reports 1.4.0 – the update was not applied" in str(result)
    assert time.monotonic() - started < 2  # no wait for a second pass


# ---- Two-step update: the device installs the update a second time by itself


def second_pass_views(mgr, seen):
    """hook for ota_run: records the step view and the shown progress at each answer."""
    return lambda _version: seen.append((mgr.install_step_view(A), mgr.devices[A].get("ota_progress")))


def running_for(monkeypatch, uptime):
    """shelly.link_status reports the running time uptime (0: the device just restarted;
    a large value: it kept running, the connection was lost). Returns the list of reads."""
    reads = []

    async def link(*_args, **_kwargs):
        reads.append(uptime)
        return {"uptime": uptime, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", link)
    return reads


def serve_again(mgr, address="192.168.1.10", at=2, seen=None):
    """hook for ota_run: before the at-th answer on the old version 2.1.1 the download server
    serves the file again to address (the device's own one by default). seen: step views."""
    old_answers = []

    def hook(version):
        if seen is not None:
            seen.append(mgr.install_step_view(A))
        if version == "2.1.1":
            old_answers.append(version)
        if len(old_answers) == at and not hook.done:
            hook.done = True
            mgr.may_download("x.zip", address)
            mgr.record_download("x.zip", address)

    hook.done = False
    return hook


async def test_ota_two_step_update_confirmed_after_second_pass(mgr, ota_install, monkeypatch):
    """2.1.1 -> 2.2.0 crosses 2.2.0: back on 2.1.1 after the restart, the app waits for the
    second pass (step install with second_pass, reboot while down) and confirms 2.2.0."""
    seen = []
    result, dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1", "2.1.1", None, "2.2.0"],
                                         old="2.1.1", target="2.2.0", hook=second_pass_views(mgr, seen))
    assert result == (True, None) and dev["status"] == manager_core.STATUS_CURRENT
    passes = [(view["step"], progress) for view, progress in seen if view and view["second_pass"]]
    assert ("install", None) in passes and ("reboot", None) in passes  # no stale progress of the first pass
    install = next(view for view, _ in seen if view and view["second_pass"])
    assert (install["n"], install["usual"], install["give_up"]) == (4, 0.3, 0.4)


@pytest.mark.parametrize("signal", ["device", "offer"])
async def test_ota_two_step_by_device_steps_or_offer(mgr, ota_install, monkeypatch, signal):
    """1.4.0 -> 1.5.0 does not cross 2.2.0: the device's nsteps or the offer with several
    steps (step_target "") still makes the app wait for the second pass."""
    asked = []

    async def nsteps(_session, _origin, version, _auth=None):
        asked.append(version)
        return 1 if signal == "device" else None

    monkeypatch.setattr(shelly, "update_nsteps", nsteps)
    options = {"step_target": ""} if signal == "offer" else {}
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "1.4.0", None, "1.5.0"], **options)
    assert result == (True, None) and asked == ["1.5.0"]


async def test_ota_two_step_second_pass_never_comes(mgr, ota_install, monkeypatch):
    """Nothing starts within TWO_STEP_START_S: an error that says to start the update again;
    the file stays provided for the retry, nothing more is served after the error."""
    result, dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                         full=True)
    assert result is False and dev["status"] == manager_core.STATUS_ERROR and dev["install_failed"]
    assert dev["message"] == ("After the restart the Shelly still reports 2.1.1. The update to 2.2.0 can run in two "
                              "steps, but the second step did not start within 0.4 s – start the update again")
    assert mgr.events.entries[-1]["event"] == "failed" and "two_step" not in mgr.events.entries[-1]
    assert not mgr.may_download("x.zip", "192.168.1.10")


async def test_ota_two_step_other_version_is_an_error(mgr, ota_install, monkeypatch):
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1", "2.1.5"], old="2.1.1",
                                          target="2.2.0")
    assert isinstance(result, shelly.ShellyError) and "reports 2.1.5 instead of 2.2.0" in str(result)


async def test_second_pass_download_is_served_again(mgr, ota_install, monkeypatch):
    """During the second pass the file is still served to the device; a new download starts
    the second pass. Back on the old version after its restart (it runs shorter than the gap):
    the update was not applied."""
    running_for(monkeypatch, 0)
    served, old_answers = [], []

    def hook(version):
        if version == "2.1.1":
            old_answers.append(version)
        if len(old_answers) == 2 and not served:  # the first answer on 2.1.1 started the wait
            served.append(mgr.may_download("x.zip", "192.168.1.10"))
            mgr.record_download("x.zip", "192.168.1.10")

    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1", "2.1.1", None, "2.1.1"],
                                          old="2.1.1", target="2.2.0", hook=hook)
    assert served == [True]
    assert isinstance(result, shelly.ShellyError) and "still reports 2.1.1 – the update was not applied" in str(result)


async def test_second_pass_restart_cut_off_while_down(mgr, ota_install, monkeypatch):
    """The device goes down shortly before TWO_STEP_START_S ends: the second pass has started,
    so the boot limit applies – without an answer the error is "No answer", not "did not start"."""
    versions = [None, *["2.1.1"] * 14, None]
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0")
    assert isinstance(result, shelly.ShellyError) and "No answer from the Shelly within 0.3 s" in str(result)


async def test_two_step_log_mark(mgr, ota_install, monkeypatch):
    """A confirmed two-step installation is marked in the log; a normal one is not."""
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1", None, "2.2.0"], old="2.1.1",
                                          target="2.2.0", full=True)
    entry = mgr.events.entries[-1]
    assert result is True and entry["event"] == "confirmed" and entry["two_step"] is True
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "1.5.0"], full=True)
    assert result is True and "two_step" not in mgr.events.entries[-1]


async def test_polling_waits_for_the_second_pass(run_install, monkeypatch):
    """Without OTA events: downloaded, restarted, back on 2.1.1 – the limit grows by the
    second-pass window, and 2.2.0 after the usual limit is confirmed."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 0.8)
    running_for(monkeypatch, 0)
    ok, diagnosis, dev, polls = await run_install("2.1.1", "2.2.0", ["2.1.1", None, *["2.1.1"] * 35, "2.2.0"],
                                                  served=True)
    assert ok and diagnosis is None and polls > 30 and dev["status"] == manager_core.STATUS_CURRENT


async def test_polling_second_pass_missing_is_unconfirmed(run_install, monkeypatch, mgr):
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 0.4)
    running_for(monkeypatch, 0)
    ok, diagnosis, dev, _polls = await run_install("2.1.1", "2.2.0", ["2.1.1", None, "2.1.1"], served=True)
    assert not ok and dev["status"] == manager_core.STATUS_UNCLEAR
    assert diagnosis == ("The Shelly still reports 2.1.1. The update to 2.2.0 can run in two steps, but the second "
                         "step did not finish – check the device, then install again")
    assert mgr.install_steps[A]["second_pass"]


@pytest.mark.parametrize("uptime", [None, 10_000])
async def test_polling_lost_connection_is_no_second_pass(run_install, monkeypatch, mgr, uptime):
    """One poll without answer while the first pass still downloads, then the old version: the
    device kept running (or its running time is unknown), so no second pass is shown, the limit
    stays, and 2.2.0 in one pass is no two-step installation."""
    asked = []

    async def nsteps(*_args, **_kwargs):
        asked.append(True)
        return 1

    monkeypatch.setattr(shelly, "update_nsteps", nsteps)
    reads = running_for(monkeypatch, uptime)
    ok, diagnosis, _dev, _polls = await run_install("2.1.1", "2.2.0", ["2.1.1", None, "2.1.1", "2.2.0"], served=True)
    assert ok and diagnosis is None
    assert not mgr.install_steps[A]["second_pass"] and not asked and reads[-1:] == [uptime]
    assert mgr.install_steps[A]["give_up"] == manager_installs.INSTALL_WAIT_S


async def test_second_pass_lost_connection_during_download_goes_on(mgr, ota_install, monkeypatch):
    """One poll without answer during the new download, then the old version again: the device
    kept running (the connection was lost), so the second pass goes on with its total limit and
    the target version is confirmed."""
    running_for(monkeypatch, 10_000)
    seen = []
    versions = [None, "2.1.1", "2.1.1", None, "2.1.1", "2.1.1", "2.2.0"]
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, seen=seen))
    assert result == (True, None)
    after = [view for view in seen if view and view["second_pass"]]
    assert [view["step"] for view in after][-2:] == ["install", "install"]
    assert (after[-1]["give_up"], after[-1]["usual"]) == (0.6, manager_installs.STEP_USUAL_POLLING_S)


async def test_second_pass_total_limit_after_the_new_download(mgr, ota_install, monkeypatch):
    """After the new download the whole second pass has TWO_STEP_FINISH_S: still the old version
    then is an error that names the limit and says to start the update again; the pill can turn
    yellow before it (usual below give_up)."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 5)
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 0.2)
    monkeypatch.setattr(manager_installs, "STEP_USUAL_POLLING_S", 0.1)
    seen = []
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, seen=seen))
    assert isinstance(result, shelly.ShellyError)
    assert str(result) == ("After the restart the Shelly still reports 2.1.1. The update to 2.2.0 can run in two "
                           "steps, but the second step did not finish within 0.2 s – start the update again")
    downloading = [view for view in seen if view and view["give_up"] == 0.2]
    assert downloading and downloading[-1]["usual"] < downloading[-1]["give_up"]


def other_device(mgr, status=manager_core.STATUS_CURRENT, file=None):
    """A second known device B at 192.168.1.11 (with file: its installation of that file runs)."""
    mgr.devices[B] = {"name": "Hall", "gen": 2, "origin": "http://192.168.1.11", "mac": "BB", "status": status,
                      "file": file, "version": "2.1.1"}
    if file is not None:
        mgr.installing.add(B)


async def test_second_pass_counts_an_unattributable_download_of_the_only_installation(mgr, ota_install,
                                                                                      monkeypatch):
    """NAT (Docker without the sender IP, restrict_downloads_to_devices off): the download comes
    from an address of no known device. While no other device installs the file it can only be
    this device's: the second pass started, so the total limit after it applies and the target
    version after the start window is confirmed."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    mgr.restrict_downloads = False
    versions = [None, *["2.1.1"] * 30, "2.2.0"]
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, address="172.30.32.1"))
    assert result == (True, None)
    assert time.monotonic() - started > manager_installs.TWO_STEP_START_S  # confirmed after the start window


async def test_second_pass_never_counts_the_download_of_another_known_device(mgr, ota_install, monkeypatch):
    """A download from the address of another known Shelly is that device's: the start window stays."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    mgr.restrict_downloads = False
    other_device(mgr)
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, address="192.168.1.11"))
    assert isinstance(result, shelly.ShellyError) and "did not start within 0.4 s" in str(result)


async def test_second_pass_never_counts_an_ambiguous_download(mgr, ota_install, monkeypatch):
    """NAT while another device installs the same file: the download cannot be attributed, so it
    does not start the second pass and the start window stays as it is."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    mgr.restrict_downloads = False
    other_device(mgr, manager_core.STATUS_INSTALLING, "x.zip")
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, address="172.30.32.1"))
    assert isinstance(result, shelly.ShellyError) and "did not start within 0.4 s" in str(result)
    assert time.monotonic() - started < 2  # not the total limit of a started second pass


async def test_second_pass_never_counts_the_download_of_an_installation_still_sending_its_command(
        mgr, ota_install, monkeypatch):
    """NAT: B installs the same file but its status is not installing yet (it still waits for the
    answer to its update command, and the Shelly already downloads). B's download does not count
    for A: the start window stays, with its own error."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    mgr.restrict_downloads = False
    other_device(mgr, manager_core.STATUS_READY, "x.zip")
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr, address="172.30.32.1"))
    assert isinstance(result, shelly.ShellyError) and "did not start within 0.4 s" in str(result)
    assert time.monotonic() - started < 2  # not the total limit of a started second pass


async def test_second_pass_judges_a_nat_download_when_it_arrives(mgr, ota_install, monkeypatch):
    """NAT: B's download arrives while B installs the same file, and B's installation ends before
    A's next poll (e.g. an ota_error). The download stays B's: the start window of A stays."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    mgr.restrict_downloads = False
    other_device(mgr, manager_core.STATUS_INSTALLING, "x.zip")
    serve = serve_again(mgr, address="172.30.32.1")

    def hook(version):
        serve(version)
        if serve.done and B in mgr.installing:  # B ends right after its download
            mgr.devices[B]["status"] = manager_core.STATUS_ERROR
            mgr.installing.discard(B)

    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0",
                                          hook=hook)
    assert isinstance(result, shelly.ShellyError) and "did not start within 0.4 s" in str(result)


def test_nat_downloads_are_attributed_to_the_only_installation(mgr):
    """A GET from an address of no known device counts for the installation of its file only
    while it is the only one; the device's own address always counts for it."""
    dev = install_device(mgr)
    mgr.restrict_downloads = False
    mgr.installing.add(A)
    assert mgr.may_download("x.zip", "172.30.32.1")
    mgr.record_download("x.zip", "172.30.32.1")
    assert mgr._own_downloads(A, dev) == 1
    other_device(mgr, manager_core.STATUS_READY, "x.zip")
    mgr.record_download("x.zip", "172.30.32.1")  # two installations: B's or A's
    mgr.record_download("x.zip", "192.168.1.11")  # B's own address: never A's
    mgr.record_download("x.zip", "192.168.1.10")  # A's own address
    assert mgr._own_downloads(A, dev) == 2 and mgr._own_downloads(B, mgr.devices[B]) == 1


def nat_batch(mgr, own=None, finish=4):
    """hook for ota_run behind NAT while device B installs the same file: before the 2nd old
    answer of A the download server serves the file to the NAT address (B's download), before
    the finish-th old answer B leaves the installing status; own: before that old answer A
    downloads the file again (NAT, B is done)."""
    old_answers = []

    def hook(version):
        if version != "2.1.1":
            return
        old_answers.append(version)
        if len(old_answers) in (2, own):
            mgr.may_download("x.zip", "172.30.32.1")
            mgr.record_download("x.zip", "172.30.32.1")
        if len(old_answers) == finish:
            mgr.devices[B]["status"] = manager_core.STATUS_CURRENT
            mgr.installing.discard(B)

    return hook


async def test_second_pass_behind_nat_counts_from_its_own_download(mgr, ota_install, monkeypatch):
    """NAT while B installs the same file: B's download does not count for A, and B leaving the
    installing status is no download either. A's own later download (B done) starts the second
    pass, so its total limit counts from there and the target version is confirmed."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 5)
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 0.6)
    mgr.restrict_downloads = False
    other_device(mgr, manager_core.STATUS_INSTALLING, "x.zip")
    seen = []
    hook = nat_batch(mgr, own=40)

    def watched(version):
        hook(version)
        seen.append(mgr.install_step_view(A))

    versions = [None, *["2.1.1"] * 50, "2.2.0"]
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                          hook=watched)
    assert result == (True, None)
    limits = [view["give_up"] for view in seen if view and view["second_pass"]]
    assert limits.index(0.6) > 30  # the total limit only from A's own download (the 40th old answer) on


async def test_second_pass_a_finished_batch_is_no_download(mgr, ota_install, monkeypatch):
    """NAT while B installs the same file: after B finished, A goes down and answers on its old
    version again, having restarted. Without a download of its own that is no "not applied":
    the start window goes on and ends with its own error."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    running_for(monkeypatch, 0)
    mgr.restrict_downloads = False
    other_device(mgr, manager_core.STATUS_INSTALLING, "x.zip")
    versions = [None, *["2.1.1"] * 5, None, "2.1.1"]
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                          hook=nat_batch(mgr))
    assert isinstance(result, shelly.ShellyError) and "did not start within 0.4 s" in str(result)


def test_the_address_of_an_installing_device_is_always_counted(mgr):
    """The diagnosis keeps MAX_SERVED_IPS addresses per file, but the download of a device that
    installs the file is counted even when they are taken (earlier installations of a batch)."""
    dev = install_device(mgr)
    dev["status"] = manager_core.STATUS_INSTALLING
    mgr.downloads["x.zip"] = {"served": {f"192.168.2.{n}": 1 for n in range(manager_installs.MAX_SERVED_IPS)},
                              "rejected": set()}
    mgr.record_download("x.zip", "192.168.3.1")  # another client: not recorded
    mgr.record_download("x.zip", "192.168.1.10")
    assert "192.168.3.1" not in mgr.downloads["x.zip"]["served"]
    assert mgr.downloads["x.zip"]["served"]["192.168.1.10"] == 1


async def test_second_pass_download_during_a_gap_is_checked_for_a_restart(mgr, ota_install, monkeypatch):
    """The device downloads the file again while it does not answer (weak Wi-Fi), then answers
    on its old version and runs shorter than the gap: it restarted after the new download, so
    the update was not applied – at once, not after the total limit."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    reads = running_for(monkeypatch, 0)
    gaps = []

    def hook(version):
        if version is None:
            gaps.append(version)
            if len(gaps) == 2:  # the gap of the second pass (the first one is the restart of the first pass)
                mgr.may_download("x.zip", "192.168.1.10")
                mgr.record_download("x.zip", "192.168.1.10")

    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1", "2.1.1", None, "2.1.1"],
                                          old="2.1.1", target="2.2.0", hook=hook)
    assert isinstance(result, shelly.ShellyError) and "still reports 2.1.1 – the update was not applied" in str(result)
    assert time.monotonic() - started < 2 and reads[-1] == 0


def refused_after(monkeypatch, refusal, first=1):
    """shelly.link_status answers the first reads (the pre-check before the update command),
    then raises refusal (a refused or blocked sign-in). Returns the list of reads."""
    reads = []

    async def link(*_args, **_kwargs):
        reads.append(len(reads) + 1)
        if len(reads) > first:
            raise refusal
        return {"uptime": None, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", link)
    return reads


@pytest.mark.parametrize("refusal", [shelly.AuthBlockedError("blocked"), shelly.AuthError("password")])
async def test_refused_running_time_after_the_command_keeps_the_installation(mgr, ota_install, monkeypatch,
                                                                            refusal):
    """Second pass over the device connection: the running time after a gap meets a refused or
    blocked sign-in. That is an unknown running time (no restart), the second pass goes on and
    is confirmed; no further signed request goes to the device (later gaps read nothing)."""
    reads = refused_after(monkeypatch, refusal)
    versions = [None, "2.1.1", "2.1.1", None, "2.1.1", None, "2.1.1", "2.2.0"]
    result, dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                         hook=serve_again(mgr), full=True)
    assert result is True and dev["status"] == manager_core.STATUS_CURRENT and not dev.get("install_failed")
    assert mgr.events.entries[-1]["event"] == "confirmed" and reads == [1, 2]  # pre-check, then one refused read


async def test_refused_update_steps_end_the_signed_requests(mgr, ota_install, monkeypatch):
    """A refused sign-in while the device steps are read (two-step signal): no signal from the
    device, and the running time after a later gap is not read either."""
    reads = running_for(monkeypatch, 0)
    asked = []

    async def nsteps(*_args, **_kwargs):
        asked.append(True)
        raise shelly.AuthBlockedError("blocked")

    monkeypatch.setattr(shelly, "update_nsteps", nsteps)
    versions = [None, "2.1.1", "2.1.1", None, "2.1.1", "2.2.0"]
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, versions, old="2.1.1", target="2.2.0",
                                          hook=serve_again(mgr))
    assert result == (True, None) and asked == [True] and reads == [0]  # only the pre-check read
    assert mgr.install_steps[A]["signin_refused"]


def test_no_signed_version_query_after_a_refusal(mgr, monkeypatch):
    """After a refused sign-in in the installation the version queries carry no credentials."""
    monkeypatch.setattr(mgr.credentials, "auth_for", lambda *_a: "credentials")
    mgr._set_step(A, "install")
    assert mgr._poll_auth(A)(2) == "credentials"
    mgr._update_step(A, signin_refused=True)
    mgr._set_step(A, "reboot")  # stays with the installation
    assert mgr._poll_auth(A)(2) is None and mgr._signin_refused(A)


async def test_refused_version_query_ends_the_signed_requests(mgr, monkeypatch):
    """A version query after the update command signs Shelly.GetDeviceInfo only if /shelly lacks
    a field. A refused or blocked sign-in there is no answer and is recorded once: the next
    queries carry no credentials."""
    monkeypatch.setattr(mgr.credentials, "auth_for", lambda *_a: "credentials")
    dev = install_device(mgr)
    mgr._set_step(A, "verify")
    sent = []

    async def device_info(_session, _origin, auth_for=None, _on_identity=None):
        sent.append(auth_for(2))
        raise shelly.AuthBlockedError("blocked") if len(sent) == 1 else shelly.AuthError("password required")

    monkeypatch.setattr(shelly, "device_info", device_info)
    assert await mgr._poll_version(A, dev) is None and mgr._signin_refused(A)
    assert await mgr._poll_version(A, dev) is None
    assert sent == ["credentials", None]


async def test_ota_refused_version_query_keeps_the_installation(mgr, ota_install, monkeypatch):
    """Over the device connection: a version query after the restart meets a refused sign-in. The
    installation goes on, the later queries are unsigned, and the target version is confirmed."""
    refused = []

    def hook(version):
        if version == "refused":
            refused.append(version)
            raise shelly.AuthError("password")

    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "refused", "1.5.0"], hook=hook)
    assert result == (True, None) and refused and mgr._signin_refused(A)


async def test_polling_refused_version_query_keeps_the_installation(run_install, monkeypatch, mgr):
    """Without the device connection: the same – no error, no further signed request."""

    def hook(version):
        if version == "refused":
            raise shelly.AuthBlockedError("blocked")

    ok, diagnosis, _dev, _polls = await run_install("1.4.0", "1.5.0", ["refused", "1.5.0"], hook=hook)
    assert ok and diagnosis is None and mgr._signin_refused(A)


async def test_ota_error_during_the_second_pass_ends_it_at_once(mgr, ota_install, monkeypatch):
    """An ota_error that arrives while the app waits for the second pass (the device WebSocket is
    still open, e.g. after a timed-out query) ends the installation at once with the device's
    error, not after the start window with the generic one."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 5)
    wait = mgr._await_second_pass

    async def second_pass(device_id, dev, ota, version, polling=False):
        async def fail():
            await asyncio.sleep(0.1)
            ota["error"] = "image check failed"  # as _read_ota_events records it
            ota["failed"].set()

        task = asyncio.create_task(fail())
        try:
            return await wait(device_id, dev, ota, version, polling)
        finally:
            await task

    monkeypatch.setattr(mgr, "_await_second_pass", second_pass)
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None, "2.1.1"], old="2.1.1", target="2.2.0")
    assert isinstance(result, shelly.OtaError) and "image check failed" in str(result)
    assert time.monotonic() - started < 2


async def test_polling_refused_running_time_is_no_error(run_install, monkeypatch, mgr):
    """Without the device connection: a refused or blocked running-time read after the gap is an
    unknown running time – the wait goes on (here: the target version), never an error, and no
    further signed request is sent."""
    reads = refused_after(monkeypatch, shelly.AuthBlockedError("blocked"))
    answers = ["2.1.1", None, "2.1.1", None, "2.1.1", "2.2.0"]
    ok, diagnosis, dev, _polls = await run_install("2.1.1", "2.2.0", answers, served=True)
    assert ok and diagnosis is None and dev["status"] == manager_core.STATUS_CURRENT
    assert reads == [1, 2] and mgr.install_steps[A]["signin_refused"]


async def test_polling_second_pass_steps_follow_the_events_path(run_install, monkeypatch, mgr):
    """Without the device connection the second pass shows the same steps: "install" with
    second_pass and the usual time of the second pass counted from its start (not yellow at
    once), "reboot" while the device does not answer, "install" again after it."""
    running_for(monkeypatch, 0)
    seen = []
    answers = ["2.1.1", None, "2.1.1", "2.1.1", None, None, "2.1.1", "2.2.0"]
    ok, _diagnosis, _dev, _polls = await run_install("2.1.1", "2.2.0", answers, served=True,
                                                     hook=lambda _v: seen.append(mgr.install_step_view(A)))
    assert ok
    second = [view for view in seen if view["second_pass"]]
    assert [view["step"] for view in second] == ["install", "install", "reboot", "reboot", "install"]
    assert (second[0]["usual"], second[0]["late"], second[0]["give_up"]) == (
        manager_installs.TWO_STEP_USUAL_S, False, manager_installs.TWO_STEP_START_S)
    assert second[0]["seconds"] == 0 and second[-1]["usual"] == manager_installs.TWO_STEP_USUAL_S


async def test_polling_second_pass_has_the_total_limit_after_its_new_download(run_install, monkeypatch, mgr):
    """Without the device connection: once the device downloads the file again, the second pass
    has TWO_STEP_FINISH_S – the target version after the start window is still confirmed."""
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 0.2)
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 3)
    running_for(monkeypatch, 0)
    seen = []
    answers = ["2.1.1", None, *["2.1.1"] * 40, "2.2.0"]
    ok, diagnosis, dev, _polls = await run_install("2.1.1", "2.2.0", answers, served=True,
                                                   hook=serve_again(mgr, at=12, seen=seen))
    assert ok and diagnosis is None and dev["status"] == manager_core.STATUS_CURRENT
    downloading = [view for view in seen if view and view["give_up"] == 3]
    assert downloading and downloading[-1]["usual"] == manager_installs.STEP_USUAL_POLLING_S


async def test_polling_second_pass_other_version_is_unconfirmed(run_install, monkeypatch):
    """Another version during the second pass without the device connection: unconfirmed with
    that version as hint (as on the rest of the polling path)."""
    running_for(monkeypatch, 0)
    ok, diagnosis, dev, _polls = await run_install("2.1.1", "2.2.0", ["2.1.1", None, "2.1.1", "2.1.5"],
                                                   served=True)
    assert not ok and dev["status"] == manager_core.STATUS_UNCLEAR
    assert diagnosis == "The Shelly reports 2.1.5 instead of the target version 2.2.0"


async def test_update_nsteps_reads_the_available_updates(monkeypatch):
    """Sys.GetStatus available_updates: nsteps of the entry with the target version (stable or
    beta, compared as version numbers); 0 is a value; anything else, or a failed request, is None –
    except a refused or blocked sign-in, which is raised."""
    from conftest import REAL_UPDATE_NSTEPS

    answer = {}

    async def rpc(_session, _origin, method, *_a, **_k):
        assert method == "Sys.GetStatus"
        if isinstance(answer.get("raise"), BaseException):
            raise answer["raise"]
        if answer.get("slow"):
            await asyncio.sleep(1)
        return answer["status"]

    monkeypatch.setattr(shelly, "_rpc", rpc)
    monkeypatch.setattr(shelly, "NSTEPS_TIMEOUT_S", 0.05)
    cases = [
        ({"available_updates": {"stable": {"version": "2.2.0", "nsteps": 1}}}, 1),
        ({"available_updates": {"beta": {"version": "2.2.0", "nsteps": 0}}}, 0),
        ({"available_updates": {"stable": {"version": "2.2.1", "nsteps": 1}, "beta": {"version": "2.2.0"}}}, None),
        ({"available_updates": {"stable": {"version": "2.2.0", "nsteps": True}}}, None),
        ({"available_updates": {"stable": {"version": "2.2.0", "nsteps": "1"}}}, None),
        ({"available_updates": {"stable": {"version": "2.2.0", "nsteps": 99}}}, None),
        ({"available_updates": {"stable": {"version": "2.2.0-beta1", "nsteps": 1}}}, None),
        ({"available_updates": {"stable": {"version": None, "nsteps": 1}}}, None),
        ({"available_updates": []}, None),
        ({}, None),
    ]
    for status, expected in cases:
        answer.update(status=status)
        assert await REAL_UPDATE_NSTEPS(None, "http://h", "2.2.0") == expected, status
    for failure in (shelly.ShellyError("x"), TimeoutError()):
        answer["raise"] = failure
        assert await REAL_UPDATE_NSTEPS(None, "http://h", "2.2.0") is None
    for refusal in (shelly.AuthBlockedError("blocked"), shelly.AuthError("password")):
        answer["raise"] = refusal  # the caller must know: no further signed request
        with pytest.raises(type(refusal)):
            await REAL_UPDATE_NSTEPS(None, "http://h", "2.2.0")
    answer.update(slow=True, status=cases[0][0])
    answer["raise"] = None
    assert await REAL_UPDATE_NSTEPS(None, "http://h", "2.2.0") is None  # own time limit


async def test_ota_no_answer_after_restart_is_an_error(mgr, ota_install, monkeypatch):
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, [None])
    assert isinstance(result, shelly.ShellyError) and "No answer from the Shelly within" in str(result)
    assert time.monotonic() - started < 2


async def test_ota_no_restart_is_an_error(mgr, ota_install, monkeypatch):
    """Applied, but the WebSocket stays open and the device keeps answering the old version."""
    result, _dev, _phases = await ota_run(mgr, monkeypatch, DONE, ["1.4.0"], keep_open=True)
    assert isinstance(result, shelly.ShellyError) and "did not restart" in str(result)


async def test_ota_restart_seen_by_polling(mgr, ota_install, monkeypatch):
    """WebSocket still open, the device stops answering: restart; then the new version."""
    result, dev, phases = await ota_run(mgr, monkeypatch, DONE, [None, None, "1.5.0"], keep_open=True)
    assert result == (True, None) and "restarting" in phases


async def test_ota_stall_without_progress_is_an_error(mgr, ota_install, monkeypatch):
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 40}]
    result, dev, _phases = await ota_run(mgr, monkeypatch, events, ["1.4.0"], keep_open=True)
    assert isinstance(result, shelly.ShellyError) and "stopped at 40 %" in str(result)


async def test_ota_stall_limit_is_longer_with_a_weak_signal(mgr, ota_install, monkeypatch):
    """A weak Wi-Fi signal at the start (-80 dBm or lower): the longer stall limit applies."""
    monkeypatch.setattr(manager_installs, "OTA_STALL_WEAK_S", 0.8)

    async def link(*_args, **_kwargs):
        return {"uptime": 100, "rssi": -85}

    monkeypatch.setattr(shelly, "link_status", link)
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 40}]
    started = time.monotonic()
    result, _dev, _phases = await ota_run(mgr, monkeypatch, events, ["1.4.0"], keep_open=True)
    assert isinstance(result, shelly.ShellyError) and "for 0.8 s" in str(result)
    assert time.monotonic() - started >= 0.8 and mgr.install_step_view(A) is not None  # _install alone keeps it


async def test_ota_websocket_lost_before_applied_falls_back_to_polling(mgr, ota_install, monkeypatch):
    events = [{"event": "ota_progress", "msg": "", "progress_percent": 40}]
    result, _dev, phases = await ota_run(mgr, monkeypatch, events, ["1.4.0", "1.4.0", "1.5.0"])
    assert result == (True, None) and "restarting" not in phases
    # The step shows the limits of the polling, not those of the device events
    view = mgr.install_step_view(A)
    assert view["step"] == "install" and view["usual"] == manager_installs.STEP_USUAL_POLLING_S
    assert view["give_up"] == manager_installs.INSTALL_WAIT_S


async def test_no_websocket_falls_back_to_http(mgr, ota_install, monkeypatch):
    """conftest: no device WebSocket -> the update command goes over HTTP; Gen1 always HTTP."""
    for gen in (2, 1):
        dev = install_device(mgr, gen=gen)
        monkeypatch.setattr(manager_installs, "INSTALL_NO_DOWNLOAD_S", 0.1)
        ok, diagnosis = await mgr._install(A, dev, "s")
        assert not ok and "never requested" in diagnosis
    assert ota_install["http"] == 2


async def test_target_version_from_another_shelly_is_unconfirmed(mgr):
    """An installation succeeds only on the device itself: the target version reported with
    another MAC address (or generation) leaves the result unconfirmed with the reason and the
    entry as it is; the same MAC address confirms it."""
    dev = install_device(mgr)
    dev["mac"] = "AABBCC00000A"
    for other in ({"mac": "FFFFFFFFFFFF", "gen": 2}, {"mac": "AABBCC00000A", "gen": 1}):
        result = await mgr._confirm(A, dev, {**other, "version": "1.5.0", "build": "b-new"})
        assert result == (False, shelly.ANOTHER_SHELLY)
        assert dev["status"] == manager_core.STATUS_UNCLEAR and dev["version"] == "1.4.0"
        assert (dev["mac"], dev["gen"], dev["file"]) == ("AABBCC00000A", 2, "x.zip")
    result = await mgr._confirm(A, dev, {"mac": "AABBCC00000A", "gen": 2, "version": "1.5.0", "build": "b-new"})
    assert result == (True, None) and dev["status"] == manager_core.STATUS_CURRENT and dev["version"] == "1.5.0"


async def test_download_diagnosis_per_device(mgr):
    for key, ip in ((A, "192.168.1.10"), (B, "192.168.1.11")):
        mgr.devices[key] = {"status": manager_core.STATUS_READY, "file": "x.zip", "origin": f"http://{ip}"}
    mgr.installing.update({A, B})
    assert mgr.may_download("x.zip", "192.168.1.10")
    mgr.record_download("x.zip", "192.168.1.10")
    assert mgr._downloaded(mgr.devices[A]) and not mgr._downloaded(mgr.devices[B])
    mgr._reset_download(B, mgr.devices[B])  # B starts: A's record stays
    assert mgr._downloaded(mgr.devices[A])
    mgr.record_download("x.zip", "172.30.32.1")  # NAT: cannot be attributed
    assert mgr._downloaded(mgr.devices[B])


async def test_only_get_counts_as_served(mgr, monkeypatch):
    content = b"x" * 2048
    name = hashlib.sha256(content).hexdigest() + ".zip"
    data_paths.FW_DIR.mkdir(parents=True, exist_ok=True)
    (data_paths.FW_DIR / name).write_bytes(content)
    mgr.devices[A] = {"status": manager_core.STATUS_READY, "file": name, "origin": "http://127.0.0.1"}
    mgr.installing.add(A)
    async with TestClient(TestServer(download_server.build_download_app(mgr))) as client:
        assert (await client.head(f"/{name}")).status == 200
        assert not mgr._downloaded(mgr.devices[A])
        r = await client.get(f"/{name}")
        assert r.status == 200 and await r.read() == content
    assert mgr.downloads[name]["served"] == {"127.0.0.1": 1}


async def test_file_served_only_during_its_installation(mgr):
    """Download server: a provided update is served only while its device is installing –
    never while it is only provided (Ready), also not from the device's own address, and
    no longer after the installation, whatever its status says; while a two-step update
    waits for its second pass (the device stays in installing) the file stays served. By
    default only to the installing Shelly's own address."""
    mgr.devices[A] = {"status": manager_core.STATUS_READY, "file": "x.zip", "origin": "http://192.168.1.10"}
    assert not mgr.may_download("x.zip", "192.168.1.10")
    assert "x.zip" not in mgr.downloads  # nothing recorded for a file that is not served
    mgr.installing.add(A)
    assert mgr.may_download("x.zip", "192.168.1.10") and not mgr.may_download("x.zip", "192.168.1.99")
    mgr.devices[A]["status"] = manager_core.STATUS_INSTALLING  # also between both passes of a two-step update
    assert mgr.may_download("x.zip", "192.168.1.10")
    mgr.installing.discard(A)  # the installation ended (a retry keeps the file provided)
    assert not mgr.may_download("x.zip", "192.168.1.10")


async def test_a_complete_download_counts_as_a_passed_test(mgr):
    """Only a GET of the installing device from its own address that sent the whole file
    (200, or 206 up to the last byte) is recorded (served_ok, last_download, persisted):
    never HEAD or a partial range; a device that is not installing is not served at all.
    The file answer carries the security headers. Shown only while the download base URL
    stays the same."""
    content = b"x" * 2048
    name = hashlib.sha256(content).hexdigest() + ".zip"
    data_paths.FW_DIR.mkdir(parents=True, exist_ok=True)
    (data_paths.FW_DIR / name).write_bytes(content)
    dev = mgr.devices[A] = {"name": "Kitchen", "status": manager_core.STATUS_READY, "file": name, "origin": "http://127.0.0.1"}
    async with TestClient(TestServer(download_server.build_download_app(mgr))) as client:
        r = await client.get(f"/{name}")
        assert r.status == 404 and "served_ok" not in dev  # provided, not installing: not served
        dev["status"] = manager_core.STATUS_INSTALLING
        mgr.installing.add(A)
        assert (await client.head(f"/{name}")).status == 200 and "served_ok" not in dev
        r = await client.get(f"/{name}", headers={"Range": "bytes=0-99"})
        assert r.status == 206 and len(await r.read()) == 100 and "served_ok" not in dev
        r = await client.get(f"/{name}", headers={"Range": "bytes=100-"})
        assert r.status == 206 and len(await r.read()) == 1948
        assert "sandbox" in r.headers["Content-Security-Policy"] and r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Cache-Control"] == "no-store" and "Server" not in r.headers  # the counted answer as well
    assert dev["served_ok"]["url"] == OPTIONS["download_base_url"] and dev["served_ok"]["at"] > 0
    assert mgr.last_download == {**dev["served_ok"], "device": "Kitchen"}
    stored = json.loads(data_paths.STATE_FILE.read_text())
    assert stored["last_download"] == mgr.last_download and stored["devices"][A]["served_ok"] == dev["served_ok"]
    state = mgr.public_state()
    view = next(d for d in state["devices"] if d["id"] == A)
    assert view["served_ok"] == dev["served_ok"]["at"]
    assert state["last_download"] == {"at": dev["served_ok"]["at"], "device": "Kitchen"}
    mgr.download_base = "http://192.168.1.3:8098"  # recorded with another address: not shown
    state = mgr.public_state()
    assert state["last_download"] is None and next(d for d in state["devices"] if d["id"] == A)["served_ok"] is None


async def test_a_download_is_shown_only_with_the_host_port_it_was_made_with(mgr):
    """A complete download stores the host port of the download server; after a change
    of the port outside the app options (read anew from the Supervisor) it is not shown.
    A port not known when recorded or now is not compared."""
    dev = mgr.devices[A] = {"name": "Kitchen", "status": manager_core.STATUS_INSTALLING, "file": "f.zip"}
    mgr.host_port, mgr.host_port_known = 8098, True
    mgr.record_served(A, "f.zip")
    assert dev["served_ok"]["port"] == 8098 and mgr.last_download["port"] == 8098
    assert mgr.current_download(dev["served_ok"]) == dev["served_ok"]["at"]
    mgr.host_port = 8099
    assert mgr.current_download(dev["served_ok"]) is None and mgr.public_state()["last_download"] is None
    mgr.host_port_known = False
    assert mgr.current_download(dev["served_ok"]) == dev["served_ok"]["at"]
    mgr.record_served(A, "f.zip")
    assert dev["served_ok"]["port"] is None
    mgr.host_port_known = True
    assert mgr.current_download(dev["served_ok"]) == dev["served_ok"]["at"]
    assert manager_core.valid_served({"at": 5, "url": "u", "port": None})
    assert not manager_core.valid_served({"at": 5, "url": "u", "port": True})
    assert not manager_core.valid_served({"at": 5, "url": "u", "port": 0})


async def test_a_download_cut_off_by_the_shelly_does_not_count(mgr, monkeypatch):
    """The installing device closes the connection during the transfer: the download is
    not recorded as a passed test (served_ok, last_download)."""
    content = os.urandom(1024) * (32 * 1024)  # 32 MB: more than the socket buffers hold
    name = hashlib.sha256(content).hexdigest() + ".zip"
    data_paths.FW_DIR.mkdir(parents=True, exist_ok=True)
    (data_paths.FW_DIR / name).write_bytes(content)
    dev = mgr.devices[A] = {"name": "Kitchen", "status": manager_core.STATUS_INSTALLING, "file": name,
                            "origin": "http://127.0.0.1"}
    mgr.installing.add(A)
    ended, failed = asyncio.Event(), []
    prepare = download_server.CountedFile.prepare

    async def watched(self, request):
        """The counted answer; the event is set when it ended (sent or failed)."""
        try:
            return await prepare(self, request)
        except OSError as err:
            failed.append(err)
            raise
        finally:
            ended.set()

    monkeypatch.setattr(download_server.CountedFile, "prepare", watched)
    async with TestServer(download_server.build_download_app(mgr)) as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(f"GET /{name} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await writer.drain()
        assert (await reader.readuntil(b"\r\n")).startswith(b"HTTP/1.1 200")
        await reader.readexactly(64 * 1024)
        writer.transport.abort()  # cut off: unread data, the connection is reset
        await asyncio.wait_for(ended.wait(), 10)
    assert mgr.downloads[name]["served"] == {"127.0.0.1": 1}  # the transfer started
    assert failed and "served_ok" not in dev and mgr.last_download is None


def test_whole_file_rule():
    """200 counts, 206 only up to the last byte, other statuses never."""
    def answer(status, content_range=None):
        response = web.StreamResponse(status=status)
        if content_range:
            response.headers["Content-Range"] = content_range
        return response

    assert download_server.sent_whole_file(answer(200))
    assert download_server.sent_whole_file(answer(206, "bytes 100-2047/2048"))
    assert not download_server.sent_whole_file(answer(206, "bytes 0-99/2048"))
    assert not download_server.sent_whole_file(answer(206))
    assert not download_server.sent_whole_file(answer(304))


# ---------------------------------------------------------------- No check after installations


async def test_no_check_follows_an_installation(mgr, net, updating):
    """A confirmed installation (no intermediate version) is not followed by a check:
    no server request, no check log entry; the next version comes at the next check."""
    await mgr.scan()
    mgr.last_scan -= 5
    before, checks, calls = mgr.last_scan, len(mgr.events.entries), net.offer_calls
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    dev = mgr.devices[A]
    assert dev["version"] == "1.5.0" and dev["status"] == manager_core.STATUS_CURRENT and dev["updated"] is True
    assert mgr.last_scan == before and net.offer_calls == calls and not mgr.checking
    assert [e["kind"] for e in mgr.events.entries[checks:]] == ["install", "install"]
    net.offer_version = "1.6.0"
    await mgr.check_device(A)
    assert mgr.devices[A]["pending_version"] == "1.6.0"


async def test_intermediate_version_is_followed_by_a_check_of_the_device(mgr, net, updating):
    """After a confirmed intermediate version the device is checked at once (log
    trigger "step") and the next step is provided – not installed."""
    net.steps = {"1.4.0": "1.5.0"}
    net.offer_version = "1.7.0"
    await mgr.scan()
    assert mgr.devices[A]["step_target"] == "1.7.0"
    checks = len(mgr.events.entries)
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    dev = mgr.devices[A]
    assert dev["version"] == "1.5.0" and dev["status"] == manager_core.STATUS_READY
    assert dev["pending_version"] == "1.7.0" and dev.get("step_target") is None and "updated" not in dev
    kinds = [(e["kind"], e.get("trigger"), e.get("user")) for e in mgr.events.entries[checks:]]
    assert kinds[-1] == ("check", "step", "alice") and [k[0] for k in kinds].count("install") == 2
    assert not mgr._step_checks and not mgr.checking


async def test_no_check_after_an_intermediate_version_once_a_sign_in_was_refused(mgr, net, updating, monkeypatch):
    """The device refused or blocked a sign-in after the update command: the check after the
    intermediate version would read it with signed requests, so it is skipped. The installation
    stays confirmed and the next step comes with the next check of the device."""
    net.steps = {"1.4.0": "1.5.0"}
    net.offer_version = "1.7.0"
    await mgr.scan()
    trigger = shelly.trigger_update
    checked = []

    async def refused(*args, **kwargs):
        await trigger(*args, **kwargs)
        mgr._update_step(A, signin_refused=True)  # as a refused read after the command does

    async def check_device(*args, **kwargs):
        checked.append(args)

    monkeypatch.setattr(shelly, "trigger_update", refused)
    monkeypatch.setattr(mgr, "check_device", check_device)
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    dev = mgr.devices[A]
    assert dev["version"] == "1.5.0" and dev["status"] == manager_core.STATUS_CURRENT and dev["updated"] is True
    assert not checked and not mgr._step_checks


async def test_stored_version_offered_on_server_error_can_be_installed(mgr, net, updating):
    """The manual option on a server error: installable with the risk acknowledgment
    only (web UI), logged as unverified; the marker ends with the installation."""
    store(mgr, "Plus1", "1.6.0")
    net.offer_error = shelly.ShellyError("408, 'Request Timeout'")
    await mgr.scan()
    dev = mgr.devices[A]
    assert dev["store_fallback"] is True and dev["status"] == manager_core.STATUS_ERROR
    assert await mgr.install(A, dev["sha256"], "alice") is True
    assert dev["version"] == "1.6.0" and "store_fallback" not in dev and dev["updated"] is True
    started = [e for e in mgr.events.entries if e["kind"] == "install"][-2]
    assert started["unverified"] is True
# ---------------------------------------------------------------- "Updated" mark and texts


async def test_updated_mark_stays_until_the_next_user_check(mgr, net, updating):
    """A confirmed installation marks the device as just updated: a single check of
    the device or a full check ends it."""
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    assert await mgr.install(C, mgr.devices[C]["sha256"], "alice") is True
    state = {d["id"]: d for d in mgr.public_state()["devices"]}
    assert state[A]["updated"] is True and state[A]["status"] == manager_core.STATUS_CURRENT and not state[B]["updated"]
    await mgr.check_device(A)
    assert "updated" not in mgr.devices[A] and mgr.devices[C]["updated"] is True
    await mgr.scan()
    assert "updated" not in mgr.devices[C]


async def test_unconfirmed_installation_keeps_the_mark(mgr, net, updating):
    """An unconfirmed installation stays in "Updates available" (status unconfirmed)
    until the next check of the device; a refused one (nothing provided) does not."""
    await mgr.scan()
    updating["accept"] = False  # the Shelly keeps its version
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is False
    assert mgr.devices[A]["status"] == manager_core.STATUS_UNCLEAR and mgr.devices[A]["updated"] is True
    assert await mgr.install(B, "0" * 64, "alice") is False  # nothing provided for B
    assert "updated" not in mgr.devices[B]
    await mgr.check_device(A)
    assert "updated" not in mgr.devices[A] and mgr.devices[A]["status"] == manager_core.STATUS_READY


async def test_no_updated_mark_after_downgrade(mgr, net, updating):
    await mgr.scan()
    _, older = store(mgr, "Plus1", "1.3.0")
    assert await mgr.install(B, older, "alice", downgrade=True) is True
    assert "updated" not in mgr.devices[B] and mgr.devices[B]["version"] == "1.3.0"


def test_diagnosis_after_a_download_recommends_websocket_debugging(mgr):
    """The hint for a Shelly that fetched the file but kept its version."""
    dev = {"file": "x.zip", "version": "2.0.3", "origin": "http://192.168.1.10"}
    mgr.downloads["x.zip"] = {"served": {"192.168.1.10": 1}, "rejected": set()}
    text = mgr._install_diagnosis(dev)
    assert text.endswith("check the device log or the Shelly's web interface and try again with enabled websocket debugging")
    assert "still reports 2.0.3" in text


# ---------------------------------------------------------------- Failed installations and retry


async def test_failed_installation_stays_provided_for_a_retry(mgr, net, updating, monkeypatch):
    """A failed installation keeps its file: error status with the marker
    install_failed (UI: "Updates available" with checkbox and Install), approval,
    store lock and Firmware tab as for a ready device; a retry may succeed; the next
    check of the device ends the marker."""
    await mgr.scan()
    real_trigger = shelly.trigger_update

    async def refuse(*_args):
        raise shelly.ShellyError("Update refused")

    monkeypatch.setattr(shelly, "trigger_update", refuse)
    dev, sha = mgr.devices[A], mgr.devices[A]["sha256"]
    assert await mgr.install(A, sha, "alice") is False
    assert dev["status"] == manager_core.STATUS_ERROR and dev["install_failed"] is True
    assert {d["id"]: d for d in mgr.public_state()["devices"]}[A]["install_failed"] is True
    assert mgr.approval_matches(A, sha) and dev["file"] in mgr._in_use()
    assert {"id": A, "name": dev["name"]} in next(f for f in mgr.firmware_list() if f["name"] == dev["file"])["devices"]
    assert not mgr.may_download(dev["file"], "192.168.1.10")  # served only while installing
    monkeypatch.setattr(shelly, "trigger_update", real_trigger)
    assert await mgr.install(A, sha, "alice") is True  # retry
    assert dev["status"] == manager_core.STATUS_CURRENT and "install_failed" not in dev
    monkeypatch.setattr(shelly, "trigger_update", refuse)
    assert await mgr.install(C, mgr.devices[C]["sha256"], "alice") is False
    assert mgr.devices[C]["install_failed"] is True
    await mgr.check_device(C)  # the next check of the device ends the marker
    assert "install_failed" not in mgr.devices[C] and mgr.devices[C]["status"] == manager_core.STATUS_READY


async def test_failed_downgrade_is_not_retryable(mgr, net, updating, monkeypatch):
    await mgr.scan()
    _, older = store(mgr, "Plus1", "1.3.0")

    async def refuse(*_args):
        raise shelly.ShellyError("Update refused")

    monkeypatch.setattr(shelly, "trigger_update", refuse)
    assert await mgr.install(B, older, "alice", downgrade=True) is False
    assert mgr.devices[B]["status"] == manager_core.STATUS_ERROR and "install_failed" not in mgr.devices[B]
    assert not mgr.approval_matches(B, older)


def test_ota_error_text_depends_on_the_download(mgr):
    """ota_error after the device fetched its file: the device rejected the firmware
    (e.g. too old for a direct update); without a download: reachability hint."""
    dev = {"file": "x.zip", "origin": "http://192.168.1.10", "pending_version": "1.7.6"}
    text = mgr._ota_error_text(dev, "error")
    assert "reachable from the Shelly" in text and "rejected it" not in text
    assert "failed connection to the download server like this" in text
    assert text.endswith("(IP of Home Assistant, port from the Network section).")  # host port not known
    mgr.host_port, mgr.host_port_known = 8099, True
    assert mgr._ota_error_text(dev, "error").endswith("(LAN IP address of Home Assistant, port 8099).")
    mgr.downloads["x.zip"] = {"served": {}, "rejected": {"172.30.33.1"}}
    assert mgr._ota_error_text(dev, "error").endswith(
        "Download rejected: request came from 172.30.33.1, not from the device IP 192.168.1.10. "
        "Disable the option restrict_downloads_to_devices.")
    mgr.downloads["x.zip"] = {"served": {"192.168.1.10": 1}, "rejected": set()}
    text = mgr._ota_error_text(dev, "error")
    assert "downloaded the firmware but rejected it" in text and "intermediate version" in text
    assert "1.7.6" in text and "reachable" not in text


# ---------------------------------------------------------------- Download server: rejected requests


def test_rejected_requests_are_logged_once_per_client_and_window(caplog):
    caplog.set_level("WARNING", logger="sfm.download")
    rejects, t = download_server.RejectLog(), 1_000_000.0
    for i in range(5):
        rejects.rejected("a.zip", "192.168.1.50", now=t + i)
    rejects.rejected("a.zip", "192.168.1.51", now=t + 10)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["Download rejected: a.zip from 192.168.1.50", "Download rejected: a.zip from 192.168.1.51"]
    caplog.clear()
    rejects.rejected("a.zip", "192.168.1.50", now=t + download_server.REJECT_WINDOW_S + 1)
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0].startswith("4 more rejected download request(s) from 192.168.1.50 since ")
    assert lines[1] == "Download rejected: a.zip from 192.168.1.50" and len(lines) == 2


def test_rejected_clients_are_limited(caplog):
    caplog.set_level("WARNING", logger="sfm.download")
    rejects, t = download_server.RejectLog(), 1_000_000.0
    for i in range(download_server.REJECT_MAX_CLIENTS + 10):
        rejects.rejected("a.zip", f"10.0.{i // 250}.{i % 250}", now=t)
    assert len(rejects.clients) == download_server.REJECT_MAX_CLIENTS + 1  # + "other clients"
    assert rejects.clients[download_server.OTHER_CLIENTS][1] == 9
    assert len(caplog.records) == download_server.REJECT_MAX_CLIENTS + 1


async def test_download_server_limits_rejection_warnings(mgr, caplog):
    caplog.set_level("WARNING", logger="sfm.download")
    name = "a" * 64 + ".zip"
    async with TestClient(TestServer(download_server.build_download_app(mgr))) as client:
        for _ in range(20):
            assert (await client.get(f"/{name}")).status == 404
    assert len([r for r in caplog.records if r.name == "sfm.download"]) == 1


async def test_unexpected_error_ends_the_installation_as_failed(mgr, net, monkeypatch):
    """An error no code path expects must not leave the device "installing": it is
    shown and logged as a failed installation that can be retried."""
    await mgr.scan()
    sha = mgr.devices[A]["sha256"]

    async def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(mgr, "_install", broken)
    assert await mgr.install(A, sha, "alice") is False
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and dev["install_failed"] is True
    assert "Unexpected error (RuntimeError: boom)" in dev["message"]
    assert A not in mgr.installing and mgr.approval_matches(A, sha)
    failed = [e for e in mgr.events.entries if e["kind"] == "install"][-1]
    assert failed["event"] == "failed" and failed["ok"] is False and failed["user"] == "alice"


async def test_restart_first_waits_until_the_device_answers(run_install, monkeypatch):
    """"Restart the device first": restart command, then the device must answer again
    before the pre-check and the update command."""
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.05)  # this fake device never goes down
    order = []

    async def restart(*_args):
        order.append("restart")

    monkeypatch.setattr(shelly, "restart", restart)
    original = manager_installs.Installs._install

    async def install(self, device_id, dev, sha, restart_first=False, user=None):
        return await original(self, device_id, dev, sha, True, user)

    monkeypatch.setattr(manager_installs.Installs, "_install", install)
    ok, _diagnosis, _dev, _polls = await run_install("1.4.0", "1.5.0", ["1.4.0", "1.5.0"], served=True)
    assert ok and order == ["restart"]


RESTART_DEV = {"name": "Kitchen", "gen": 2, "origin": "http://192.168.1.10", "mac": "AA", "file": "x.zip",
               "version": "1.4.0", "pending_version": "1.5.0", "pending_build": "b-old"}


def restart_fakes(monkeypatch, answers, uptimes=(10**6,)):
    """Fake device for "Restart the device first": answers[i] is the i-th /shelly
    answer (an exception is raised, a dict returned; the last one repeats); uptimes[i]
    the i-th running time of shelly.link_status (same rules; default: running long
    before the restart). Returns the list of calls ("restart", "info", "uptime",
    "trigger") in order."""
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0)
    calls = []

    async def info(*_args, **_kwargs):
        answer = answers[min(calls.count("info"), len(answers) - 1)]
        calls.append("info")
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def restart(*_args):
        calls.append("restart")

    async def trigger(*_args):
        calls.append("trigger")

    async def link_status(*_args):
        answer = uptimes[min(calls.count("uptime"), len(uptimes) - 1)]
        calls.append("uptime")
        if isinstance(answer, BaseException):
            raise answer
        return {"uptime": answer, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", link_status)
    monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly, "device_info", info)
    monkeypatch.setattr(shelly, "trigger_update", trigger)
    return calls


async def test_restart_first_checks_the_device_before_the_restart(mgr, monkeypatch):
    """Another device at the address (MAC) or another build: nothing is restarted."""
    calls = restart_fakes(monkeypatch, [{"mac": "BB", "build": "b-old"}])
    with pytest.raises(shelly.ShellyError, match="changed since the check"):
        await mgr._install(A, dict(RESTART_DEV), "s", restart_first=True)
    assert calls == ["info"]


async def test_restart_first_waits_for_a_slow_shutdown(mgr, monkeypatch):
    """A device that still answers after the restart command is not taken as back:
    the installation starts only after it stopped answering and answers again."""
    me = {"mac": "AA", "build": "b-old"}
    calls = restart_fakes(monkeypatch, [me, me, me, TimeoutError(), me])
    monkeypatch.setattr(mgr, "_await_target_version", lambda *_a: asyncio.sleep(0, (True, None)))
    monkeypatch.setattr(mgr, "_update_over_websocket", lambda *_a: asyncio.sleep(0, None))
    await mgr._install(A, dict(RESTART_DEV), "s", restart_first=True)
    # check, restart, two answers while going down (each with a running time from before the
    # restart), no answer, back, check again, Wi-Fi signal before the command, update
    assert calls == ["info", "restart", "info", "uptime", "info", "uptime", "info", "info", "info", "uptime", "trigger"]


async def test_restart_first_without_answer_installs_nothing(mgr, monkeypatch):
    """No answer within the limit after the restart: error, no update command."""
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.05)
    calls = restart_fakes(monkeypatch, [{"mac": "AA", "build": "b-old"}, TimeoutError()])
    with pytest.raises(shelly.ShellyError, match="did not answer within 2 minutes"):
        await mgr._install(A, dict(RESTART_DEV), "s", restart_first=True)
    assert "restart" in calls and "trigger" not in calls


async def test_restart_from_the_row_shows_restarting(mgr, monkeypatch):
    """Restart of the device row: "restarting" until the device answers again, then the
    status from before; no answer within RESTART_WAIT_S: the device shows the error. The
    identity of the device is read once before the command."""
    me = {"version": "1.4.0"}
    calls = restart_fakes(monkeypatch, [me, shelly.ShellyError("down"), me])
    mgr.devices[A] = dict(RESTART_DEV, status="ready", message="Provided, not installed")
    await mgr.restart_watched(A)
    assert calls == ["info", "restart"] and A in mgr.restarting
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == A)["activity"] == "restarting"
    ended = mgr.restarting[A]
    await mgr.watch_restart(A)
    assert A not in mgr.restarting and ended.is_set() and mgr.devices[A]["status"] == "ready"
    calls = restart_fakes(monkeypatch, [me, shelly.ShellyError("down")])
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.05)
    await mgr.restart_watched(A)
    await mgr.watch_restart(A)
    dev = mgr.devices[A]
    assert A not in mgr.restarting and dev["status"] == "error" and dev["unreachable"] is True
    assert "after the restart" in dev["message"]


async def test_restart_without_a_pause_ends_at_the_running_time(mgr, monkeypatch):
    """A Shelly that restarts between two queries (no pause seen) is back as soon as its
    running time is shorter than the time since the command – not only after
    RESTART_DOWN_S. A refused sign-in at that read ends the reads of the running time
    (no further signed request); the wait then ends after RESTART_DOWN_S as before."""
    me = {"version": "1.4.0"}
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 60)
    monkeypatch.setattr(manager_installs, "RESTART_UPTIME_MARGIN_S", -1)  # the test runs within a second
    calls = restart_fakes(monkeypatch, [me], uptimes=[10**6, 0])
    mgr.devices[A] = dict(RESTART_DEV, status="ready", message="Provided, not installed")
    await mgr.restart_watched(A)
    await asyncio.wait_for(mgr.watch_restart(A), 5)
    assert calls == ["info", "restart", "info", "uptime", "info", "uptime"] and A not in mgr.restarting
    assert mgr.devices[A]["status"] == "ready"
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.05)
    calls = restart_fakes(monkeypatch, [me], uptimes=[shelly.AuthError("refused")])
    await mgr.restart_watched(A)
    await asyncio.wait_for(mgr.watch_restart(A), 5)
    assert calls.count("uptime") == 1 and A not in mgr.restarting


async def test_failed_restart_command_leaves_no_restart(mgr, monkeypatch):
    """A restart command the device refuses raises for the dialog and ends the restart."""
    mgr.devices[A] = dict(RESTART_DEV, status="ready", message="Provided, not installed")

    async def refused(*_args):
        raise shelly.ShellyError("refused")

    monkeypatch.setattr(shelly, "restart", refused)
    with pytest.raises(shelly.ShellyError, match="refused"):
        await mgr.restart_watched(A)
    assert A not in mgr.restarting


# ---- Weak Wi-Fi: tolerance before the update command, restart or lost connection, steps


@pytest.fixture
def weak_wifi(mgr, monkeypatch, quick_install):
    """Installs over HTTP (no WebSocket) with short pauses before the update command;
    answers: one item per pre-check (an exception is raised), then the version 1.5.0.
    link: the answer of link_status (running time, Wi-Fi signal)."""
    monkeypatch.setattr(manager_installs, "PRECHECK_PAUSE_S", 0.01)
    monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
    state = {"answers": [], "link": {"uptime": 3600, "rssi": -84}, "sent": 0, "trigger": [], "steps": []}

    async def device_info(*_args, **_kwargs):
        state["steps"].append(mgr.install_step_view(A))
        answer = state["answers"].pop(0) if state["answers"] else {"version": "1.5.0"}
        if isinstance(answer, BaseException):
            raise answer
        return {"mac": "AA", "build": "b-old", "version": "1.4.0", **answer}

    async def link(*_args, **_kwargs):
        if isinstance(state["link"], BaseException):
            raise state["link"]
        return state["link"]

    async def trigger(*_args):
        state["sent"] += 1
        if state["trigger"]:
            raise state["trigger"].pop(0)

    class NoChannel:
        """The device WebSocket is not usable: the command goes over HTTP."""

        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            raise OSError("refused")

    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "link_status", link)
    monkeypatch.setattr(shelly, "trigger_update", trigger)
    monkeypatch.setattr(shelly, "OtaChannel", NoChannel)
    return state


async def run_weak(mgr, monkeypatch):
    """Install the ready device A through the whole path (log entries, steps)."""
    dev = install_device(mgr)
    dev["sha256"] = "s"
    monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
    ok = await mgr.install(A, "s", "u")
    return ok, dev, mgr.events.entries[-1]


async def test_lost_connection_before_the_command_is_tried_again(mgr, monkeypatch, weak_wifi):
    """No answer twice, then an answer with a running time longer than the gap: one lost
    connection – the command is sent once, the result is green with a hint line."""
    weak_wifi["answers"] = [TimeoutError(), OSError("unreachable"), {}]
    ok, dev, entry = await run_weak(mgr, monkeypatch)
    assert ok and weak_wifi["sent"] == 1 and entry["event"] == "confirmed"
    assert entry["detail"] == "Connection to the Shelly lost once while waiting – tried again (weak Wi-Fi: -84 dBm)"
    precheck = [s for s in weak_wifi["steps"] if s and s["step"] == "precheck"]
    assert [s["attempt"] for s in precheck] == [1, 2, 3] and precheck[1]["late"]
    assert any(s and s["step"] == "install" and s["rssi"] == -84 for s in weak_wifi["steps"]) and precheck[0]["n"] == 3 and precheck[0]["of"] == 6
    assert mgr.install_step_view(A) is None and dev["status"] == manager_core.STATUS_CURRENT


async def test_restart_before_the_command_installs_nothing(mgr, monkeypatch, weak_wifi):
    """An answer after the gap with a running time shorter than the gap: the Shelly
    restarted on its own – nothing is sent, the installation fails with the time."""
    weak_wifi["answers"] = [TimeoutError(), {}]

    async def link(*_args, **_kwargs):
        return {"uptime": 0 if weak_wifi["answers"] == [] else 3600, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", link)
    ok, dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and weak_wifi["sent"] == 0 and entry["event"] == "failed"
    assert entry["detail"] == ("The Shelly restarted unexpectedly before the update command (running for 0 s). "
                               "Nothing was installed.")
    assert dev["status"] == manager_core.STATUS_ERROR


async def test_no_answer_in_all_attempts_installs_nothing(mgr, monkeypatch, weak_wifi):
    """Five unanswered pre-checks: error with the attempts, nothing sent; the Wi-Fi
    signal is named when it was read and weak."""
    weak_wifi["answers"] = [TimeoutError()] * 5
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and weak_wifi["sent"] == 0
    assert entry["detail"].startswith("Connection to the Shelly lost before the update command – no answer in 5 attempts")
    assert entry["detail"].endswith("Nothing was installed.")
    # Signal read at the first answer, then the connection is lost while the command is refused
    weak_wifi["answers"] = [{}] + [TimeoutError()] * 4
    weak_wifi["trigger"] = [aiohttp_connector_error()]
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and entry["detail"].endswith("Nothing was installed. Wi-Fi signal: -84 dBm (weak).")


async def test_window_limits_the_attempts(mgr, monkeypatch, weak_wifi):
    """The attempts end with the window even before the fifth one."""
    monkeypatch.setattr(manager_installs, "PRECHECK_WINDOW_S", 0.005)
    weak_wifi["answers"] = [TimeoutError()] * 5
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and "no answer in 1 attempts" in entry["detail"]


async def test_a_refusal_is_not_tried_again(mgr, monkeypatch, weak_wifi):
    """The device answers with a refusal (other firmware): no further attempt."""
    weak_wifi["answers"] = [{"build": "b-new"}, {}]
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and weak_wifi["sent"] == 0 and "changed since the check" in entry["detail"]
    assert weak_wifi["answers"] == [{}]


@pytest.mark.parametrize("refusal", [
    shelly.AuthError("The Shelly rejected the password"),
    shelly.AuthBlockedError("The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again"),
])
async def test_refused_sign_in_of_the_link_read_installs_nothing(mgr, monkeypatch, weak_wifi, refusal):
    """Reading running time and Wi-Fi signal is optional, but a refused or blocked sign-in
    stops the installation before the update command: the command would be refused the
    same way, and one more signed request is one more failed attempt on the device."""
    weak_wifi["link"] = refusal
    ok, dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and weak_wifi["sent"] == 0 and entry["event"] == "failed" and entry["detail"] == str(refusal)
    assert dev["status"] == manager_core.STATUS_ERROR


def aiohttp_connector_error():
    """A connection that was never made (nothing was sent)."""
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey

    key = ConnectionKey("192.168.1.10", 80, False, None, None, None, None)
    return aiohttp.ClientConnectorError(key, OSError(113, "No route to host"))


async def test_command_is_resent_only_if_it_never_left(mgr, monkeypatch, weak_wifi):
    """HTTP: no connection = the command did not leave, it is sent again after a new
    pre-check; no answer to a sent command = never sent twice, the installation waits."""
    weak_wifi["answers"] = [{}, {}]
    weak_wifi["trigger"] = [aiohttp_connector_error()]
    ok, *_ = await run_weak(mgr, monkeypatch)
    assert ok and weak_wifi["sent"] == 2
    weak_wifi.update(answers=[{}], sent=0, trigger=[TimeoutError()])
    ok, *_ = await run_weak(mgr, monkeypatch)
    assert ok and weak_wifi["sent"] == 1


async def test_weak_signal_doubles_the_stall_limit(mgr):
    """60 s without progress, 120 s with a weak Wi-Fi signal at the start (-80 dBm and lower)."""
    for rssi, limit in ((None, 60), (-79, 60), (-80, 120), (-90, 120)):
        mgr.install_steps[A] = {"rssi": rssi}
        assert mgr._stall_limit(A) == limit


def test_step_view_turns_late(mgr):
    """The pill turns yellow once a step takes longer than usual, or from the second attempt.
    The second pass of a two-step update stays with the following steps."""
    install_device(mgr)
    mgr._set_step(A, "verify", give_up=90)
    view = mgr.install_step_view(A)
    assert (view["step"], view["n"], view["usual"], view["give_up"], view["late"]) == ("verify", 6, 30, 90, False)
    assert view["second_pass"] is False
    mgr._update_step(A, second_pass=True)
    mgr._set_step(A, "reboot", give_up=90)
    assert mgr.install_step_view(A)["second_pass"] is True
    mgr._set_step(A, "verify", give_up=90)
    mgr.install_steps[A]["quiet"] -= 31
    assert mgr.install_step_view(A)["late"] and mgr.install_step_view(A)["seconds"] == 31
    mgr._set_step(A, "precheck", give_up=60)
    mgr._update_step(A, attempt=2)
    assert mgr.install_step_view(A)["late"] and mgr.install_step_view(A)["attempts"] == 5
    shown = next(d for d in mgr.public_state()["devices"] if d["id"] == A)
    assert shown["install_step"]["step"] == "precheck"


async def test_link_status_reads_uptime_and_signal(monkeypatch):
    """Gen2+ Shelly.GetStatus (sys.uptime, wifi.rssi while connected), Gen1 /status."""
    from conftest import REAL_LINK_STATUS

    async def rpc(_session, _origin, method, *_a, **_k):
        assert method == "Shelly.GetStatus"
        return {"sys": {"uptime": 273600}, "wifi": {"status": "got ip", "rssi": -84}}

    async def get(_session, _origin, path, *_a, **_k):
        assert path == "/status"
        return {"uptime": 14, "wifi_sta": {"connected": True, "rssi": -61}}

    monkeypatch.setattr(shelly, "_rpc", rpc)
    monkeypatch.setattr(shelly, "_device_json", get)
    assert await REAL_LINK_STATUS(None, 2, "http://h") == {"uptime": 273600, "rssi": -84, "restart_required": None}
    assert await REAL_LINK_STATUS(None, 1, "http://h") == {"uptime": 14, "rssi": -61, "restart_required": None}

    async def odd(*_a, **_k):
        return {"sys": {"uptime": True, "restart_required": "yes"}, "wifi": {"status": "disconnected", "rssi": -50}}

    monkeypatch.setattr(shelly, "_rpc", odd)
    assert await REAL_LINK_STATUS(None, 2, "http://h") == {"uptime": None, "rssi": None, "restart_required": None}


@pytest.mark.parametrize("required", [True, False])
async def test_link_status_reads_a_pending_restart(monkeypatch, required):
    """Gen2+ sys.restart_required from the same Shelly.GetStatus; Gen1 never reports one."""
    from conftest import REAL_LINK_STATUS

    calls = []

    async def rpc(_session, _origin, method, *_a, **_k):
        calls.append(method)
        return {"sys": {"uptime": 5, "restart_required": required}}

    async def get(_session, _origin, path, *_a, **_k):
        calls.append(path)
        return {"uptime": 5, "restart_required": True}

    monkeypatch.setattr(shelly, "_rpc", rpc)
    monkeypatch.setattr(shelly, "_device_json", get)
    assert (await REAL_LINK_STATUS(None, 2, "http://h"))["restart_required"] is required
    assert (await REAL_LINK_STATUS(None, 1, "http://h"))["restart_required"] is None
    assert calls == ["Shelly.GetStatus", "/status"]


async def test_restart_is_measured_from_the_last_answer(mgr, monkeypatch, weak_wifi):
    """The unanswered attempt itself takes time (time-outs): a running time shorter than
    the time since the last answer is a restart, even if it is longer than the pause."""
    clock = [1000.0]
    # Only the clock of the installation (the event loop keeps the real one)
    monkeypatch.setattr(manager_installs, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    async def device_info(*_args, **_kwargs):
        if not weak_wifi["answers"]:
            clock[0] += 5  # the second attempt answers 20 s after the start
            return {"mac": "AA", "build": "b-old", "version": "1.4.0"}
        weak_wifi["answers"].pop()
        clock[0] += 15  # the first attempt times out after 15 s
        raise TimeoutError

    async def link(*_args, **_kwargs):
        return {"uptime": 16, "rssi": None}  # restarted 16 s ago: after the start, before the answer

    weak_wifi["answers"] = [object()]
    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "link_status", link)
    dev = install_device(mgr)
    with pytest.raises(shelly.ShellyError, match="restarted unexpectedly"):
        await mgr._install(A, dev, "s")
    assert weak_wifi["sent"] == 0


async def test_restart_and_install_accepts_its_own_late_restart(mgr, monkeypatch, weak_wifi):
    """Restart & install whose restart was not seen: a restart found by the running time
    is the one the app asked for – once; the installation goes on."""
    weak_wifi["answers"] = [TimeoutError(), {}]
    mgr._set_step(A, "restart")
    mgr._update_step(A, restart_unseen=True)

    async def link(*_args, **_kwargs):
        return {"uptime": 0, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", link)
    dev = install_device(mgr)
    assert await mgr._command_update(A, dev, "http://h/x.zip", None, {"dev": dev}) is None
    assert weak_wifi["sent"] == 1 and mgr.install_steps[A]["losses"] == 0
    assert mgr.install_steps[A]["restart_unseen"] is False


async def test_gen1_tolerates_a_weak_wifi_too(mgr, monkeypatch, weak_wifi):
    """Gen1 (HTTP only): the same attempts before the command."""
    weak_wifi["answers"] = [OSError("unreachable"), {}]
    dev = install_device(mgr, gen=1)
    dev["sha256"] = "s"
    monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
    assert await mgr.install(A, "s", "u") and weak_wifi["sent"] == 1
    assert mgr.events.entries[-1]["detail"].startswith("Connection to the Shelly lost once")


# ---- The device waits for a restart (sys.restart_required): restarted before the update command


@pytest.fixture
def pending_restart(monkeypatch, weak_wifi):
    """weak_wifi with a device that reports a pending restart (link: restart_required true, also
    after the restart) and short restart timings; the restart command is recorded in
    weak_wifi["order"] next to the update command ("trigger")."""
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.05)  # this fake device never goes down
    weak_wifi["link"] = {"uptime": 3600, "rssi": None, "restart_required": True}
    weak_wifi["order"] = []

    async def restart(*_args):
        weak_wifi["order"].append("restart")

    async def trigger(*_args):
        weak_wifi["sent"] += 1
        weak_wifi["order"].append("trigger")

    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly, "trigger_update", trigger)
    return weak_wifi


async def test_pending_restart_restarts_before_the_command(mgr, monkeypatch, pending_restart):
    """restart_required true at the pre-check: step "restart", the device answers again, the
    pre-check runs again and the update is installed; one restart only (the device still
    reports it), logged as restart_required (not as restarted of Restart & install)."""
    ok, dev, entry = await run_weak(mgr, monkeypatch)
    assert ok and pending_restart["order"] == ["restart", "trigger"]
    assert entry["event"] == "confirmed" and entry["restart_required"] is True and "restarted" not in entry
    steps = [s["step"] for s in pending_restart["steps"] if s]
    assert steps.index("restart") < len(steps) - 1 - steps[::-1].index("precheck") < steps.index("install")
    assert dev["status"] == manager_core.STATUS_CURRENT


@pytest.mark.parametrize("link", [{"restart_required": False}, {}])
async def test_no_pending_restart_no_restart(mgr, monkeypatch, pending_restart, link):
    """restart_required false or not reported: no restart, nothing logged about it."""
    pending_restart["link"] = {"uptime": 3600, "rssi": None, **link}
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert ok and pending_restart["order"] == ["trigger"] and "restarted" not in entry and "restart_required" not in entry


async def test_pending_restart_without_answer_installs_nothing(mgr, monkeypatch, pending_restart):
    """The device does not answer within the limit after the restart: no update command, the
    installation fails (logged as restart_required)."""
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.05)

    async def device_info(*_args, **_kwargs):
        if "restart" in pending_restart["order"]:
            raise TimeoutError
        return {"mac": "AA", "build": "b-old", "version": "1.4.0"}

    monkeypatch.setattr(shelly, "device_info", device_info)
    ok, dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and pending_restart["order"] == ["restart"] and pending_restart["sent"] == 0
    assert entry["event"] == "failed" and entry["restart_required"] is True
    assert "did not answer within 2 minutes" in entry["detail"] and dev["status"] == manager_core.STATUS_ERROR


@pytest.mark.parametrize("refusal", [shelly.AuthError("The Shelly rejected the password"), shelly.AuthBlockedError("blocked")])
async def test_pending_restart_with_a_refused_sign_in_sends_nothing(mgr, monkeypatch, pending_restart, refusal):
    """A refused or blocked sign-in at the link read of the pre-check (the read that reports
    the pending restart): neither the restart nor the update command is sent."""
    pending_restart["link"] = refusal
    ok, _dev, entry = await run_weak(mgr, monkeypatch)
    assert not ok and pending_restart["order"] == [] and pending_restart["sent"] == 0
    assert entry["event"] == "failed" and entry["detail"] == str(refusal) and "restart_required" not in entry


async def test_pending_restart_gen1_untouched(mgr, monkeypatch, pending_restart):
    """Gen1 (/status, never a pending restart): no restart before the command."""
    from conftest import REAL_LINK_STATUS

    async def status(*_args, **_kwargs):
        return {"uptime": 3600, "restart_required": True}

    monkeypatch.setattr(shelly, "link_status", REAL_LINK_STATUS)
    monkeypatch.setattr(shelly, "_device_json", status)
    dev = install_device(mgr, gen=1)
    dev["sha256"] = "s"
    monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
    assert await mgr.install(A, "s", "u") and pending_restart["order"] == ["trigger"]


async def test_pending_restart_before_a_downgrade(mgr, pending_restart):
    """A downgrade is restarted the same way before its command."""
    dev = install_device(mgr, target="1.3.0")
    dev["downgrade"] = True
    assert await mgr._command_update(A, dev, "http://h/x.zip", None, {"dev": dev}) is None
    assert pending_restart["order"] == ["restart", "trigger"] and mgr.install_steps[A]["restarted"] is True
    assert mgr.install_steps[A]["restart_required"] is True


async def test_step_is_cleared_after_a_failure(mgr, monkeypatch, weak_wifi):
    """No step stays behind: after a failed and after an unexpected error."""
    weak_wifi["answers"] = [{"build": "b-new"}]
    ok, *_ = await run_weak(mgr, monkeypatch)
    assert not ok and mgr.install_step_view(A) is None and A not in mgr.install_steps
    weak_wifi["answers"] = [RuntimeError("boom")]
    ok, *_ = await run_weak(mgr, monkeypatch)
    assert not ok and A not in mgr.install_steps and A not in mgr.installing


async def test_websocket_command_without_answer_is_never_sent_again(mgr, monkeypatch, weak_wifi):
    """Gen2+ over the device WebSocket: no answer to Shelly.Update = it may run; never a
    second command (neither WebSocket nor HTTP), the version is polled."""
    updates = []

    class SilentChannel:
        """Opens, takes the command, never answers, then closes (no OTA events)."""

        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def update(self, url):
            updates.append(url)
            return None

        async def events(self):
            return
            yield

    monkeypatch.setattr(shelly, "OtaChannel", SilentChannel)
    weak_wifi["answers"] = [{}]
    ok, *_ = await run_weak(mgr, monkeypatch)
    assert ok and len(updates) == 1 and weak_wifi["sent"] == 0


# ---------------------------------------------------------------- Devices reached over HTTPS

CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))  # certificates of the HTTPS test device


async def trusted_https_kitchen(mgr, net):
    """Kitchen (A) reached over HTTPS with a trusted certificate and its update provided."""
    net.https[A] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(A, CERT_ONE.hex(), user="u")
    await mgr.check_device(A)
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_READY and dev["origin"] == "https://192.168.1.10:443"
    return dev


async def test_certificate_that_needs_a_review_blocks_the_installation(mgr, net, updating):
    """A provided update of a device whose certificate is not trusted (or changed) cannot be
    installed: the blocker names the certificate, the device is in Attention."""
    dev = await trusted_https_kitchen(mgr, net)
    assert mgr.install_blocker(A) is None
    dev["tls_seen"] = {"sha256": CERT_TWO.hex(), "issuer": None, "not_before": None, "not_after": None, "at": 1}
    assert mgr.install_blocker(A) == manager_core.BLOCK_CERTIFICATE
    assert manager_core.section_of(dev) == manager_core.SECTION_ATTENTION
    assert mgr.install_block_text(manager_core.BLOCK_CERTIFICATE) == "The certificate of the Shelly needs your review"
    dev.pop("tls")
    assert mgr.install_blocker(A) == manager_core.BLOCK_CERTIFICATE


async def test_installation_start_refused_while_the_certificate_needs_a_review(mgr, net, updating):
    """The start of an installation itself (also a scheduled one) refuses a device whose
    certificate changed or that switched HTTPS off: nothing is started, nothing logged."""
    dev = await trusted_https_kitchen(mgr, net)
    dev["tls_seen"] = {"sha256": CERT_TWO.hex(), "issuer": None, "not_before": None, "not_after": None, "at": 1}
    assert await mgr.install(A, dev["sha256"], "alice") is False
    dev.pop("tls_seen")
    dev["https_off"] = {"at": 1}
    assert await mgr.install(A, dev["sha256"], "alice") is False
    assert dev["version"] == "1.4.0" and dev["status"] == manager_core.STATUS_READY and A not in mgr.installing
    assert not [e for e in mgr.events.entries if e["kind"] == "install"]


async def test_certificate_that_needs_a_review_blocks_the_downgrade(mgr, net, updating):
    """A downgrade is an installation: a changed certificate or HTTPS switched off blocks it
    like the update (blocker certificate), nothing is started."""
    dev = await trusted_https_kitchen(mgr, net)
    _, older = store(mgr, "Plus1", "1.3.0")
    assert mgr.downgrade_block(A) is None
    dev["tls_seen"] = {"sha256": CERT_TWO.hex(), "issuer": None, "not_before": None, "not_after": None, "at": 1}
    assert mgr.downgrade_block(A) == manager_core.BLOCK_CERTIFICATE
    assert not await mgr.install(A, older, "alice", downgrade=True)
    assert not any(e["kind"] == "install" and e.get("downgrade") for e in mgr.events.entries)
    dev.pop("tls_seen")
    dev["https_off"] = {"at": 1}
    assert mgr.downgrade_block(A) == manager_core.BLOCK_CERTIFICATE


async def test_changed_certificate_before_the_command_stops_at_once(mgr, net, updating, monkeypatch):
    """The device presents another certificate at the pre-check: the installation stops at
    once (no retry, no update command) with the certificate text; the certificate is kept."""
    dev = await trusted_https_kitchen(mgr, net)
    net.https[A] = CERT_TWO
    asked, sent = [], []
    info = shelly.device_info

    async def device_info(*args, **kwargs):
        asked.append(args[1])
        return await info(*args, **kwargs)

    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "trigger_update", lambda *args: sent.append(args))
    assert await mgr.install(A, dev["sha256"], "alice") is False
    assert dev["status"] == manager_core.STATUS_ERROR and dev["message"] == shelly.CERT_CHANGED
    assert not sent and len(asked) == 1 and dev["tls_seen"]["sha256"] == CERT_TWO.hex()
    failed = [e for e in mgr.events.entries if e["kind"] == "install"][-1]
    assert failed["event"] == "failed" and failed["detail"] == shelly.CERT_CHANGED
    assert mgr.install_blocker(A) == manager_core.BLOCK_CERTIFICATE


async def test_certificate_error_of_the_websocket_never_falls_back_to_http(mgr, net, updating, monkeypatch):
    """The OTA WebSocket fails with a certificate error (also from its constructor): nothing
    was sent and HTTP needs the same certificate – no fallback, the installation stops."""
    dev = await trusted_https_kitchen(mgr, net)
    sent = []

    class ChangedChannel:
        """The wss connection meets another certificate (raised by the constructor)."""

        def __init__(self, *_args):
            raise shelly.CertificateChangedError(shelly.CERT_CHANGED)

    monkeypatch.setattr(shelly, "OtaChannel", ChangedChannel)
    monkeypatch.setattr(shelly, "trigger_update", lambda *args: sent.append(args))
    assert await mgr.install(A, dev["sha256"], "alice") is False
    assert not sent and dev["status"] == manager_core.STATUS_ERROR and dev["message"] == shelly.CERT_CHANGED


async def test_changed_certificate_after_the_command_is_unconfirmed(mgr, net, updating, monkeypatch):
    """After the update command the device comes back with another certificate: the result
    is unconfirmed with the certificate text (not "no answer", not unreachable), the
    presented certificate is kept and the device is in Attention, not in the updates card."""
    dev = await trusted_https_kitchen(mgr, net)
    trigger = shelly.trigger_update

    async def restarts_with_a_new_certificate(*args, **kwargs):
        await trigger(*args, **kwargs)
        net.https[A] = CERT_TWO

    monkeypatch.setattr(shelly, "trigger_update", restarts_with_a_new_certificate)
    assert await mgr.install(A, dev["sha256"], "alice") is False
    assert dev["status"] == manager_core.STATUS_UNCLEAR
    assert dev["message"] == f"Target version not confirmed. {shelly.CERT_CHANGED}"
    assert not dev.get("unreachable") and dev["tls_seen"]["sha256"] == CERT_TWO.hex()
    assert manager_core.section_of(dev) == manager_core.SECTION_ATTENTION
    entry = [e for e in mgr.events.entries if e["kind"] == "install"][-1]
    assert entry["event"] == "unconfirmed" and entry["detail"] == shelly.CERT_CHANGED


async def test_restart_from_the_row_back_with_another_certificate(mgr, net, monkeypatch):
    """Restart from the device row, back with another certificate: an error with the
    certificate text, not "not reachable"; the presented certificate is kept."""
    dev = await trusted_https_kitchen(mgr, net)
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)

    async def restart(*_args):
        net.https[A] = CERT_TWO

    monkeypatch.setattr(shelly, "restart", restart)
    await mgr.restart_watched(A)
    await mgr.watch_restart(A)
    assert A not in mgr.restarting and dev["status"] == manager_core.STATUS_ERROR
    assert dev["message"] == shelly.CERT_CHANGED and dev["unreachable"] is False
    assert manager_core.cert_state(dev) == manager_core.CERT_STATE_CHANGED


async def test_backup_before_the_installation_keeps_the_certificate_error(mgr, net, updating):
    """The backup before the installation meets a changed certificate: the installation
    fails with the certificate text (not the generic backup failure)."""
    dev = await trusted_https_kitchen(mgr, net)
    mgr.backup_before_install = True
    net.https[A] = CERT_TWO
    assert await mgr.install(A, dev["sha256"], "alice") is False
    assert dev["message"] == shelly.CERT_CHANGED and dev["backup_failed"]["message"] == shelly.CERT_CHANGED


# ---- Another Shelly at the address: refused at its /shelly answer, nothing signed

OWN_INFO = {"id": "shelly-A", "mac": "AABBCC00000A", "gen": 2, "app": "Plus1", "model": "SNSW-001X16EU",
            "ver": "1.4.0", "fw_id": "b-old", "auth_en": True}
# Another Shelly whose /shelly answer lacks app, ver and fw_id: the real device_info would sign
# Shelly.GetDeviceInfo with the stored password unless the identity is compared first
FOREIGN_INFO = {"id": "shelly-A", "mac": "AABBCC0000FF", "gen": 2, "model": "SNSW-001X16EU", "auth_en": True}


def protected_device(mgr, monkeypatch):
    """Device A with a stored password and its real MAC address, ready for _install with the
    real shelly.device_info (the file check is skipped)."""
    dev = install_device(mgr)
    dev["mac"] = "AABBCC00000A"
    mgr.credentials.store(A, mgr.credentials.candidate(2, "shelly-A", "secret-pw"))
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
    return dev


@pytest.mark.parametrize("restart_first", [False, True])
async def test_pre_check_refuses_another_shelly_before_credentials(mgr, monkeypatch, restart_first):
    """Installation: another Shelly answers at the address at the pre-check (also before
    "Restart & install"). Over the real transport only its /shelly answer is read: nothing is
    signed, nothing restarted or installed, and the installation stops with "changed since the
    check"."""
    dev = protected_device(mgr, monkeypatch)
    sent = []
    monkeypatch.setattr(shelly, "restart", lambda *args: sent.append("restart"))
    monkeypatch.setattr(shelly, "trigger_update", lambda *args: sent.append("update"))
    async with aiohttp.ClientSession() as session, OtherShelly(FOREIGN_INFO, realm="shelly-A") as other:
        mgr.session = session
        dev["origin"] = other.origin
        with pytest.raises(shelly.ShellyError, match="changed since the check") as err:
            await mgr._install(A, dev, "s", restart_first=restart_first)
    assert type(err.value) is shelly.ShellyError and not sent
    assert other.requests and not other.signed and {path for _m, path, _h in other.requests} == {"/shelly"}


async def test_version_query_after_the_command_refuses_another_shelly(mgr, monkeypatch, quick_install):
    """Installation: after the update command another Shelly answers at the address. The
    version query stops at its /shelly answer (nothing signed) and the result is unconfirmed
    with "Another Shelly answers at this address", at once."""
    dev = protected_device(mgr, monkeypatch)
    async with (
        aiohttp.ClientSession() as session,
        OtherShelly(OWN_INFO, realm="shelly-A") as own,
        OtherShelly(FOREIGN_INFO, realm="shelly-A") as other,
    ):
        mgr.session = session
        dev["origin"] = own.origin

        async def trigger(*_args):
            dev["origin"] = other.origin  # the address now leads to another Shelly

        monkeypatch.setattr(shelly, "trigger_update", trigger)
        assert await mgr._install(A, dev, "s") == (False, shelly.ANOTHER_SHELLY)
    assert dev["status"] == manager_core.STATUS_UNCLEAR
    assert dev["message"] == f"Target version not confirmed. {shelly.ANOTHER_SHELLY}"
    assert not own.signed and other.requests and not other.signed
    assert {path for _m, path, _h in other.requests} == {"/shelly"}


async def test_wait_after_a_restart_never_signs_for_another_shelly(mgr, monkeypatch):
    """Waiting for the device after a restart: another Shelly at the address counts as no
    answer – only its /shelly answer is read, nothing signed."""
    dev = protected_device(mgr, monkeypatch)
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.05)
    async with aiohttp.ClientSession() as session, OtherShelly(FOREIGN_INFO, realm="shelly-A") as other:
        mgr.session = session
        dev["origin"] = other.origin
        assert await mgr._back_after_restart(A, dev, time.monotonic()) is False
    assert other.requests and not other.signed and {path for _m, path, _h in other.requests} == {"/shelly"}


# ---- Update command over HTTP: a connection not made in time

async def test_command_without_a_connection_in_time_is_sent_again(mgr, monkeypatch, weak_wifi):
    """Update command over HTTP (Gen1) through the real transport: the connection is not made
    within its limit (aiohttp ConnectionTimeoutError) – the command did not leave, so after a
    new pre-check it is sent again within the window, and arrives once."""
    received = []

    async def ota(request):
        received.append(request.path_qs)
        return web.json_response({"status": "updating"})

    app = web.Application()
    app.router.add_get("/ota", ota)
    start_connection = aiohttp.connector.aiohappyeyeballs.start_connection
    attempts = []

    async def first_never(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            await asyncio.sleep(60)  # the first connection is never made
        return await start_connection(*args, **kwargs)

    monkeypatch.setattr(shelly, "DEVICE_TIMEOUT", aiohttp.ClientTimeout(total=2, sock_connect=0.1))
    monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", first_never)
    monkeypatch.setattr(shelly, "trigger_update", REAL_TRIGGER_UPDATE)
    weak_wifi["answers"] = [{}, {}]
    async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        mgr.session = session
        dev = install_device(mgr, gen=1)
        dev["origin"] = str(server.make_url("")).rstrip("/")
        assert await mgr._command_update(A, dev, "http://h/x.zip", None, {"dev": dev}) is None
    assert len(attempts) == 2 and received == ["/ota?url=http://h/x.zip"]
    assert mgr.install_steps[A]["attempt"] == 2


# ---- Home Assistant sensors: the installation starts and ends


async def test_installation_start_and_end_wake_the_sensors(mgr, net, monkeypatch):
    """sensors_changed is set when a device starts installing and again when it ends; the
    approver reaches the installation (_install user)."""
    await mgr.scan()
    sha = mgr.devices[A]["sha256"]
    seen = []

    async def install(self, device_id, dev, sha, restart_first=False, user=None):
        seen.append((device_id in self.installing, self.sensors_changed.is_set(), user))
        self.sensors_changed.clear()
        return False, None

    monkeypatch.setattr(manager_installs.Installs, "_install", install)
    mgr.sensors_changed.clear()
    await mgr.install(A, sha, "alice")
    assert seen == [(True, True, "alice")] and mgr.sensors_changed.is_set() and A not in mgr.installing


# ---- HTTPS off after a restart of an installation (certificate removed without a restart before)


def https_off_device(mgr, monkeypatch, answers_http=True, removal="ab" * 32):
    """Device A at a pinned https origin whose port 443 refuses after the restart; the same
    device answers over plain HTTP (answers_http). removal: the pin a removal of the
    certificate taken without a restart is recorded for (None: no record). Short waits."""
    dev = install_device(mgr)
    dev["origin"] = "https://192.168.1.10:443"
    dev["tls"] = {"sha256": "ab" * 32, "since": "2026-01-01", "at": 1, "created": True}
    if removal is not None:
        dev[manager_installs.CERT_REMOVAL_PENDING] = {"at": 1, "sha256": removal}
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.1)

    async def device_info(dev_, _auth_for):
        if str(dev_["origin"]).startswith("https://"):
            raise aiohttp.ClientConnectionError("refused")
        return {"mac": dev_["mac"], "build": dev_.get("build")}

    async def presented(_ip):
        return None, True

    async def same(_dev):
        return answers_http

    monkeypatch.setattr(mgr, "_device_info", device_info)
    monkeypatch.setattr(mgr, "_read_presented", presented)
    monkeypatch.setattr(mgr, "_http_same_device", same)
    return dev


async def test_https_off_after_a_restart_goes_on_over_http(mgr, monkeypatch):
    """Waiting after a restart of an installation: port 443 refuses and the same device (MAC)
    answers over HTTP – switched back to http like after a removal (logged back_to_http with
    the approver), the device is back and the installation goes on."""
    dev = https_off_device(mgr, monkeypatch)
    assert await mgr._back_after_restart(A, dev, time.monotonic(), "alice") is True
    assert dev["origin"] == "http://192.168.1.10:80" and "tls" not in dev
    assert manager_installs.CERT_REMOVAL_PENDING not in dev
    entry = mgr.events.entries[-1]
    assert entry["action"] == "back_to_http" and entry["user"] == "alice"


@pytest.mark.parametrize("removal", [None, "cd" * 32])
async def test_https_off_after_a_restart_without_a_recorded_removal_is_never_switched(mgr, monkeypatch, removal):
    """A pinned device whose HTTPS goes off with the restart of an installation, without a
    confirmed removal of its certificate recorded (or with one recorded for another pin): it
    never falls back to http – nothing is read at port 443 or over HTTP, the wait ends without
    an answer and pin and origin stay (the next check marks HTTPS off for "Back to HTTP")."""
    dev = https_off_device(mgr, monkeypatch, removal=removal)
    probes = []

    async def presented(ip):
        probes.append(ip)
        return None, True

    monkeypatch.setattr(mgr, "_read_presented", presented)
    assert await mgr._back_after_restart(A, dev, time.monotonic(), "alice") is False
    assert dev["origin"] == "https://192.168.1.10:443" and dev["tls"]["sha256"] == "ab" * 32
    assert not probes and not [e for e in mgr.events.entries if e.get("action") == "back_to_http"]


@pytest.mark.parametrize("uptime", [0, 3600])
async def test_device_back_over_https_after_a_restart_drops_the_recorded_removal(mgr, monkeypatch, uptime):
    """The device went down, answers over its pinned HTTPS origin again and its running time
    confirms the restart: its certificate is still there, so the recorded removal is no longer
    pending. A missed answer without a confirmed restart (weak Wi-Fi) keeps the record."""
    dev = https_off_device(mgr, monkeypatch)
    monkeypatch.setattr(manager_installs, "RESTART_UPTIME_MARGIN_S", -1)
    running_for(monkeypatch, uptime)
    answers = iter([aiohttp.ClientConnectionError("down")])

    async def device_info(dev_, _auth_for):
        for err in answers:
            raise err
        return {"mac": dev_["mac"], "build": dev_.get("build")}

    async def presented(_ip):
        return None, False

    monkeypatch.setattr(mgr, "_device_info", device_info)
    monkeypatch.setattr(mgr, "_read_presented", presented)
    assert await mgr._back_after_restart(A, dev, time.monotonic(), "alice") is True
    assert (manager_installs.CERT_REMOVAL_PENDING in dev) is (uptime == 3600)
    assert dev["origin"] == "https://192.168.1.10:443"


@pytest.mark.parametrize("user, answers_http", [(None, True), ("alice", False)])
async def test_https_off_after_a_restart_needs_the_same_device_and_an_installation(mgr, monkeypatch, user, answers_http):
    """Nothing is switched for a restart from the device row (no approver) or when the device
    does not answer over HTTP as itself: the device did not come back in time."""
    dev = https_off_device(mgr, monkeypatch, answers_http)
    assert await mgr._back_after_restart(A, dev, time.monotonic(), user) is False
    assert dev["origin"] == "https://192.168.1.10:443" and "tls" in dev


# ---------------------------------------------------------------- Connection test after a failed download

OTA_FAILED = [{"event": "ota_error", "msg": "Connection error: -14"}]  # a Shelly without a connection to the app
TEST_PASSED = "the download server is reachable from it now"


@pytest.fixture
def fetches(mgr, monkeypatch):
    """shelly.fetch_test of a device that fetches the test address (state["error"]: raised
    instead); state["running"]/["most"]: tests at the same time, state["count"]: tests so far."""
    state = {"error": None, "count": 0, "running": 0, "most": 0, "delay": 0}

    async def fetch(_session, origin, url, _auth=None):
        state["count"] += 1
        state["running"] += 1
        state["most"] = max(state["most"], state["running"])
        try:
            await asyncio.sleep(state["delay"])
            if state["error"] is not None:
                raise state["error"]
            assert mgr.test_fetched(url.rsplit("/", 1)[1], origin.split("//")[1], True)
            return {"code": 200, "message": "OK"}
        finally:
            state["running"] -= 1

    monkeypatch.setattr(shelly, "fetch_test", fetch)
    return state


async def test_ota_error_without_a_download_runs_a_connection_test(mgr, ota_install, monkeypatch, fetches, caplog):
    """An ota_error without a counted download: the app tests the connection with the same
    Shelly before it writes the failure – one sentence in the message, the activity log and the
    app log; the result is kept and logged like a test of the user (approver)."""
    ok, dev, _ = await ota_run(mgr, monkeypatch, OTA_FAILED, ["1.4.0"], full=True)
    assert ok is False and fetches["count"] == 1 and mgr._test is None
    assert "Connection error: -14" in dev["message"] and dev["message"].endswith(TEST_PASSED)
    assert "). Connection test with this Shelly passed (" in dev["message"]
    tested, failed = mgr.events.entries[-2:]
    assert (tested["kind"], tested["ok"], tested["user"], tested["device"]) == ("connection", True, "u", "Kitchen")
    assert failed["event"] == "failed" and failed["detail"] == dev["message"]
    assert mgr.connection_test["ok"] is True and mgr.connection_test["url"] == str(mgr.download_base)
    lines = [r for r in caplog.records if r.getMessage() == f"Kitchen: installation failed: {dev['message']}"]
    assert len(lines) == 1 and lines[0].levelname == "WARNING"


@pytest.mark.parametrize(("error", "sentence"), [
    (shelly.ShellyError("Deadline Exceeded (code -104)"), "Connection test with this Shelly failed: "),
    (TimeoutError(), None),  # the Shelly itself does not answer: nothing is known
    (RuntimeError("bug"), None),  # an error of the test never hides the failure
])
async def test_connection_test_after_a_failure_that_does_not_pass(mgr, ota_install, monkeypatch, fetches, error, sentence):
    """A failed test names its error; a silent Shelly or an unexpected error adds no sentence
    and keeps the last result."""
    fetches["error"] = error
    ok, dev, _ = await ota_run(mgr, monkeypatch, OTA_FAILED, ["1.4.0"], full=True)
    assert ok is False and fetches["count"] == 1 and mgr.events.entries[-1]["event"] == "failed"
    if sentence is None:
        assert "Connection test" not in dev["message"] and mgr.connection_test is None
        return
    assert sentence + mgr.connection_test["error"] in dev["message"] and mgr.connection_test["ok"] is False
    assert mgr.events.entries[-2]["kind"] == "connection" and mgr.events.entries[-2]["severity"] == "error"


@pytest.mark.parametrize("reason", ["downloaded", "sign-in refused", "other error"])
async def test_no_connection_test_when_it_would_tell_nothing(mgr, ota_install, monkeypatch, fetches, reason):
    """No test after a counted download, after a refused sign-in (the test is a signed request)
    or after a failure that is no failed download."""
    events, versions = OTA_FAILED, ["1.4.0"]
    if reason == "downloaded":
        monkeypatch.setattr(mgr, "_downloaded", lambda _dev: True)
    elif reason == "sign-in refused":
        monkeypatch.setattr(mgr, "_signin_refused", lambda _id: True)
    else:
        events, versions = DONE, ["1.3.0"]
    ok, dev, _ = await ota_run(mgr, monkeypatch, events, versions, full=True)
    assert ok is False and fetches["count"] == 0 and "Connection test" not in dev["message"]


@pytest.mark.parametrize("gen", [1, 2])
async def test_firmware_never_requested_runs_a_connection_test(mgr, monkeypatch, quick_install, fetches, gen):
    """An installation that ends because the Shelly never requested the firmware (version
    polled, unconfirmed): tested as well, the sentence stands in message and log. Gen1 cannot
    fetch a test address: no test."""
    monkeypatch.setattr(manager_installs, "INSTALL_NO_DOWNLOAD_S", 0.05)
    old, target = ("1.4.0", "1.5.0") if gen == 2 else ("20230101-000000/v1.13.0-gaaaa", "20230913-112003/v1.14.0-gcb84623")
    dev = install_device(mgr, gen, old, target)
    dev["sha256"] = "s"

    async def device_info(*_args, **_kwargs):
        return {"mac": "AA", "build": "b-old", "version": old}

    async def trigger(*_args):
        return None

    monkeypatch.setattr(shelly_cloud, "file_sha256", lambda *_a: "s")
    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "trigger_update", trigger)
    monkeypatch.setattr(mgr, "approval_matches", lambda *_a: True)
    assert await mgr.install(A, "s", "u") is False
    assert dev["status"] == manager_core.STATUS_UNCLEAR and "never requested the firmware" in dev["message"]
    assert fetches["count"] == (1 if gen == 2 else 0)
    assert dev["message"].endswith(TEST_PASSED) is (gen == 2)
    assert dev["message"] == f"Target version not confirmed. {mgr.events.entries[-1]['detail']}"


async def test_connection_tests_run_one_after_the_other(mgr, monkeypatch, fetches):
    """Tests after two parallel failures and a running test of the user never overlap: the
    user's comes first; a second one of the user is refused meanwhile."""
    await mgr.scan()
    fetches["delay"] = 0.05
    failure = shelly.OtaError("failed")
    users = asyncio.create_task(mgr.run_connection_test(A, "alice"))
    await asyncio.sleep(0.01)
    after = [asyncio.create_task(mgr._test_after_failure(i, mgr.devices[i], failure, "u")) for i in (A, C)]
    await asyncio.sleep(0)
    with pytest.raises(shelly.ShellyError, match="already running"):
        await mgr.run_connection_test(A, "bob")
    assert (await users)["ok"] is True
    assert all(text.endswith(TEST_PASSED) for text in await asyncio.gather(*after))
    assert fetches["count"] == 3 and fetches["most"] == 1
    assert [e["user"] for e in mgr.events.entries if e["kind"] == "connection"] == ["alice", "u", "u"]


async def test_installation_that_never_started_is_in_the_app_log(mgr, net, updating, monkeypatch, caplog):
    """A failure before the start (the backup before the installation fails) has no entry in
    the activity log of its own, but its line in the app log."""
    await mgr.scan()

    async def no_backup(*_args):
        raise shelly.ShellyError("No backup stored")

    monkeypatch.setattr(mgr, "backup_before_installation", no_backup)
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is False
    assert "Kitchen: installation failed: No backup stored" in caplog.text
    assert not [e for e in mgr.events.entries if e["kind"] == "install"]


# ---------------------------------------------------------------- Confirmed installation, unseen restart


async def test_confirmed_installation_ends_the_error_of_the_device(mgr, net, updating):
    """A confirmed installation drops the markers of an earlier error (the device answered) and
    keeps its time in installed_at, stored with the state."""
    await mgr.scan()
    dev = mgr.devices[A]
    dev.update(unreachable=True, device_failed=True)
    before = int(time.time())
    assert await mgr.install(A, dev["sha256"], "alice") is True
    assert "unreachable" not in dev and "device_failed" not in dev and mgr.health_blocker(A) is None
    assert type(dev["installed_at"]) is int and before <= dev["installed_at"] <= time.time()
    again = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert again.devices[A]["installed_at"] == dev["installed_at"]


@pytest.mark.parametrize("answers", [True, False])
async def test_not_committed_downgrade_whose_restart_is_never_seen(mgr, monkeypatch, uncommitted, answers):
    """A downgrade has no "Restart & install": it ends with the device's own answer, or without
    an answer of the device with the text of a device that did not come back."""
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.2)
    reads = []

    async def link(*_args, **_kwargs):
        if uncommitted["restarts"]:
            reads.append(1)
            if not answers:
                raise TimeoutError
        return {"uptime": 3600, "rssi": None}

    async def unseen(*_args):
        return False

    monkeypatch.setattr(shelly, "link_status", link)
    monkeypatch.setattr(mgr, "_restarted_since", unseen)
    ok, _dev, fake, entry = await run_uncommitted(mgr, monkeypatch, uncommitted, [NOT_COMMITTED], downgrade=True)
    assert not ok and reads and len(fake.frames) == 1
    assert entry["detail"] == ("Device reports: Not committed (code -109)" if answers else manager_installs.RESTART_NO_ANSWER)


@pytest.mark.parametrize("uptime", [0, 3600])
async def test_unseen_restart_drops_the_recorded_removal_once_it_is_confirmed(mgr, monkeypatch, uptime):
    """The restart that shows only in the later wait drops a recorded removal of the
    certificate too – not before the running time confirms it."""
    dev = install_device(mgr)
    dev[manager_installs.CERT_REMOVAL_PENDING] = {"at": 1, "sha256": "ab" * 32}
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.1)
    monkeypatch.setattr(manager_installs, "RESTART_UPTIME_MARGIN_S", -1)
    running_for(monkeypatch, uptime)
    mgr.install_steps[A] = {"restart_unseen": True, "restart_at": time.monotonic()}
    if uptime:
        with pytest.raises(shelly.ShellyError):
            await mgr._await_unseen_restart(A, dev)
    else:
        await mgr._await_unseen_restart(A, dev)
    assert (manager_installs.CERT_REMOVAL_PENDING in dev) is bool(uptime)
