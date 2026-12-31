"""Device transport: every request to a Shelly against a real local HTTP server.

The other test modules replace the device requests (conftest.FakeNet); here the
public device functions of shelly.py talk to a local aiohttp server that plays the
Shelly: password challenge and its single answer (Gen2+ Digest SHA-256 checked by
the server, Gen1 Basic), no downgrade of the authentication, no redirects, the
size limit of an answer and the translation of HTTP and RPC errors. A device with an
https origin over a local TLS server with a self-signed certificate: reached only with
its pin, another certificate is "changed", no pin is "not trusted" before any
connection, redirects stay refused. Last part: the Gen1 write-back of a backup restore
over the same requests, the upload of a device backup to a device with a request body
limit (HTTP 413: smaller blocks), and the command of a device backup restore that never
reaches the device or gets no answer. No request and no WebSocket handshake names an origin
(firmware 2.2.2: refused as cross-origin), and a device without the methods of device
backups and default configurations is named as such. The dialog of one setting
(Manager.refresh_settings) sends only the requests whose values it shows. A Device settings
run whose write loses its answer reads the setting back (Manager.set_settings)."""

import asyncio
import base64
import hashlib
import inspect
import json
import re

import aiohttp
import device_tls
import manager_devices
import pytest
import shelly
import shelly_backup
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import A
from fake_shelly import NATIVE_KEY, FakeGen1, native_zip
from main import USER_AGENT

# The real functions: the net fixture (Manager tests) replaces them in every test that uses it
REAL_DEVICE_INFO, REAL_READ_SETTINGS = shelly.device_info, shelly.read_settings

REALM = "shellyplus1-a8032ab12345"  # Gen2+ device ID, also the Digest realm
PASSWORD = "pw-1"
DIGEST_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^,\s]*))')

# Answer of a Gen2+ /shelly that already is Shelly.GetDeviceInfo
GEN2_INFO = {"id": REALM, "mac": "a8032ab12345", "model": "SNSW-001X16EU", "gen": 2,
             "fw_id": "20240625-122918/1.3.3-gbdfd9b3", "ver": "1.3.3", "app": "Plus1", "auth_en": True}


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FakeDevice:
    """A Shelly on a local test server.

    routes: path -> answer (a dict becomes JSON, a web.Response is sent as it is, a
    callable gets the request and its JSON body and may be a coroutine; "*" answers
    every other path). Every request is recorded as
    (method, path with query, Authorization header, JSON body), its headers in headers.
    With a password
    every path but /shelly asks for it like the real devices: Gen2+ with a Digest
    challenge (a new nonce each time, SHA-256), Gen1 with Basic; the server checks
    the answer itself. realm is the Digest realm the device challenges with and binds
    its password to (normally its ID). challenge overrides the WWW-Authenticate header.
    blocked(signed, body) -> bool answers HTTP 429 before the password check (the
    sign-in block of firmware 2.0+); signed tells whether the request carries an
    Authorization header. ssl: TLS context of the server (origin https://127.0.0.1:<port>).
    user: the Gen1 user name the Basic answer must carry (Gen2+ always "admin")."""

    def __init__(self, gen=2, password=None, routes=None, challenge=None, blocked=None, realm=REALM, ssl=None,
                 user="admin"):
        self.gen, self.password, self.challenge, self.blocked = gen, password, challenge, blocked
        self.user = user
        self.ssl = ssl
        self.realm = realm
        self.routes = dict(routes or {})
        self.requests = []
        self.headers = []
        self.nonces = []

    def authorized(self, request, header):
        if header is None:
            return False
        if self.gen == 1:
            return header == "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        scheme, _, params = header.partition(" ")
        values = {m[0]: m[1] or m[2] for m in DIGEST_RE.findall(params)}
        ha1 = sha256(f"admin:{self.realm}:{self.password}")
        ha2 = sha256(f"{request.method}:{values.get('uri')}")
        expected = sha256(f"{ha1}:{values.get('nonce')}:{values.get('nc')}:{values.get('cnonce')}:auth:{ha2}")
        return (
            scheme == "Digest"
            and values.get("uri") == request.path_qs  # signed for exactly this request
            and values.get("realm") == self.realm
            and values.get("nonce") == self.nonces[-1]  # the nonce of the last challenge
            and values.get("algorithm") == "SHA-256"
            and values.get("response") == expected
        )

    def ask_password(self):
        if self.challenge is None and self.gen == 1:
            challenge = 'Basic realm="shelly1-B929CC"'
        elif self.challenge is None:
            self.nonces.append(str(1700000000 + len(self.nonces)))
            challenge = f'Digest qop="auth", realm="{self.realm}", nonce="{self.nonces[-1]}", algorithm=SHA-256'
        else:
            challenge = self.challenge
        return web.Response(status=401, headers={"WWW-Authenticate": challenge})

    async def handle(self, request):
        body = await request.json() if request.can_read_body else None
        header = request.headers.get("Authorization")
        self.requests.append((request.method, request.path_qs, header, body))
        self.headers.append(request.headers)
        if self.blocked is not None and self.blocked(header is not None, body):
            return web.Response(status=429, text="Too Many Requests")
        if self.password is not None and request.path != "/shelly" and not self.authorized(request, header):
            return self.ask_password()
        answer = self.routes.get(request.path, self.routes.get("*"))
        if callable(answer):
            answer = answer(request, body)
        if inspect.isawaitable(answer):
            answer = await answer
        if answer is None:
            return web.Response(status=404, text="Not Found")
        return answer if isinstance(answer, web.StreamResponse) else web.json_response(answer)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server(ssl=self.ssl)
        self.origin = str(self.server.make_url("")).rstrip("/")
        return self

    async def __aexit__(self, *_exc):
        await self.server.close()


def rpc(result):
    """Route answering a Gen2+ RPC like the device (id echoed)."""
    return lambda _request, body: {"id": body["id"], "src": REALM, "result": result}


def rpc_by_method(results):
    """/rpc route answering each method with its result (unknown methods: error 404)."""
    def answer(_request, body):
        if body["method"] not in results:
            return web.json_response({"id": body["id"], "src": REALM, "error": {
                "code": 404, "message": f"No handler for {body['method']}"}}, status=404)
        return {"id": body["id"], "src": REALM, "result": results[body["method"]]}
    return answer


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


def gen2_auth(password=PASSWORD):
    return shelly.DeviceAuth(gen=2, password=password)


async def test_gen2_identity_from_shelly_alone(session):
    """A complete /shelly answer needs no second request and no password."""
    async with FakeDevice(password=PASSWORD, routes={"/shelly": GEN2_INFO}) as dev:
        seen = []
        info = await shelly.device_info(session, dev.origin, lambda _gen: None, lambda *a: seen.append(a))
    assert info == {"auth_enabled": True, "gen": 2, "shelly_id": REALM, "type": "Plus1", "model": "SNSW-001X16EU",
                    "mac": "A8032AB12345", "version": "1.3.3", "build": "20240625-122918/1.3.3-gbdfd9b3"}
    assert seen == [(2, REALM, "A8032AB12345")]
    assert dev.requests == [("GET", "/shelly", None, None)]


async def test_device_texts_reach_the_log_without_line_breaks(session):
    """Type, model and MAC address of the device info and the text of an OTA event reach log
    lines and the activity log: line breaks and bidi controls are removed (like plain)."""
    answer = {**GEN2_INFO, "app": "Plus1\nFAKE", "model": "SNSW\u202e-001", "mac": "a8032ab12345\r"}
    async with FakeDevice(password=PASSWORD, routes={"/shelly": answer}) as dev:
        info = await shelly.device_info(session, dev.origin)
    assert (info["type"], info["model"], info["mac"]) == ("Plus1FAKE", "SNSW-001", "A8032AB12345")
    frame = {"method": "NotifyEvent", "params": {"events": [
        {"component": "sys", "event": "ota_error", "msg": "failed\nINFO fake line"}]}}
    assert shelly._ota_events(frame)[0]["msg"] == "failedINFO fake line"


async def test_identity_refused_before_credentials(session):
    """A caller that refuses the /shelly answer (on_identity raises, e.g. another MAC address)
    stops device_info before the credentials are looked up: no second, signed request."""
    short = {k: v for k, v in GEN2_INFO.items() if k != "fw_id"}
    looked_up = []

    def refuse(_gen, _sid, _mac):
        raise shelly.OtherDeviceError(shelly.ANOTHER_SHELLY)

    async with FakeDevice(password=PASSWORD, routes={"/shelly": short}) as dev:
        with pytest.raises(shelly.OtherDeviceError):
            await shelly.device_info(session, dev.origin, lambda gen: looked_up.append(gen), refuse)
    assert not looked_up and dev.requests == [("GET", "/shelly", None, None)]


async def test_gen2_digest_challenge_answered_once(session):
    """An incomplete /shelly answer: Shelly.GetDeviceInfo is asked for with the
    password; the 401 challenge is answered once with Digest SHA-256 for exactly
    that request (the server checks the response)."""
    short = {k: v for k, v in GEN2_INFO.items() if k != "fw_id"}
    routes = {"/shelly": short, "/rpc/Shelly.GetDeviceInfo": GEN2_INFO}
    async with FakeDevice(password=PASSWORD, routes=routes) as dev:
        info = await shelly.device_info(session, dev.origin, lambda gen: gen2_auth() if gen == 2 else None)
    assert info["build"] == GEN2_INFO["fw_id"]
    assert [(m, p) for m, p, _h, _b in dev.requests] == [("GET", "/shelly"), ("GET", "/rpc/Shelly.GetDeviceInfo"),
                                                       ("GET", "/rpc/Shelly.GetDeviceInfo")]
    assert dev.requests[1][2] is None and dev.requests[2][2].startswith("Digest ")


async def test_gen2_digest_signs_the_query(session):
    """A Gen2+ GET with query parameters is signed for the path with its query."""
    async with FakeDevice(password=PASSWORD, routes={"/rpc/Script.GetCode": {"data": "let a = 1;"}}) as dev:
        answer = await shelly.device_get(session, dev.origin, "/rpc/Script.GetCode", gen2_auth(),
                                         {"id": "1", "offset": "0"})
    assert answer == {"data": "let a = 1;"}
    assert 'uri="/rpc/Script.GetCode?id=1&offset=0"' in dev.requests[1][2]


async def test_gen2_rpc_with_stored_ha1(session):
    """A stored HA1 bound to the device ID answers the challenge of a JSON-RPC POST;
    the body is the RPC frame."""
    auth = shelly.DeviceAuth(gen=2, ha1=sha256(f"admin:{REALM}:{PASSWORD}"), realm=REALM)
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}) as dev:
        await shelly.restart(session, 2, dev.origin, auth)
    assert len(dev.requests) == 2
    method, path, header, body = dev.requests[1]
    assert (method, path, body) == ("POST", "/rpc", {"id": 1, "method": "Shelly.Reboot", "params": {}})
    assert 'uri="/rpc"' in header


async def test_every_request_of_a_settings_read_answers_its_own_challenge(session):
    """Each RPC of an extended settings read gets a fresh challenge; every answer
    uses the nonce of its own challenge."""
    results = {
        "Shelly.GetConfig": {"sys": {"device": {"name": "Kitchen"}}, "ble": {"enable": True}, "cloud": {"enable": True},
                             "switch:0": {"name": "Light", "initial_state": "off"}},
        "Shelly.GetStatus": {"sys": {"wakeup_period": 0}, "cloud": {"connected": True}},
        "Script.List": {"scripts": [{"name": "aioshelly_ble_integration", "running": True}]},
        "Webhook.List": {"hooks": [{"enable": True}]},
        "Schedule.List": {"jobs": []},
    }
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc_by_method(results)}) as dev:
        settings = await shelly.read_settings(session, 2, dev.origin, "Plus1", gen2_auth(), extended=True)
    assert settings["shelly_name"] == "Kitchen" and settings["cloud_connected"] is True
    assert settings["ble_proxy"] is True and settings["battery"] is False
    assert settings["actions"] is True and settings["schedules"] is False
    assert [o["key"] for o in settings["outputs"]] == ["switch:0"]
    methods = [b["method"] for _m, _p, h, b in dev.requests if h]
    assert methods == list(results) and len(dev.requests) == 2 * len(results) and len(dev.nonces) == len(results)


# Status and script list of the device of the dialog tests: connected to the cloud, proxy script running
DIALOG_RESULTS = {
    "Cloud.GetStatus": {"connected": True},
    "Shelly.GetStatus": {"cloud": {"connected": True}, "ble": {"flags": ["scanning"]}},
    "Script.List": {"scripts": [{"name": "aioshelly_ble_integration", "running": True}]},
}
BLE_ON, BLE_AUTO = {"enable": True}, {"rpc": {"enable": False}}  # a switch; firmware 2.0+: automatic
READ_AT = 1000  # settings_at of the known device before a dialog opens


@pytest.fixture
async def dialog(mgr, session, monkeypatch):
    """dialog(setting, password, cloud, ble, stored) opens the dialog of a setting for device A
    over the real transport: a Gen2+ Shelly with that configuration (NTP server "new.local"),
    known with the stored values. Returns (answer, entry of the device, names of all requests)."""
    await mgr.scan()
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    monkeypatch.setattr(shelly, "read_settings", REAL_READ_SETTINGS)
    mgr.session = session

    async def open_dialog(setting=None, password=None, cloud=True, ble=BLE_ON, stored=None):
        dev = mgr.devices[A]
        dev.pop("settings_error", None)
        dev.update(gen=2, shelly_id=REALM, ntp="old.local", cloud=True, cloud_connected=False, ble=True,
                   ble_proxy=False, ble_active=None, settings_at=READ_AT)
        dev.update(stored or {})
        if password:
            mgr.credentials.store(A, mgr.credentials.candidate(2, REALM, password))
        config = {"sys": {"device": {"eco_mode": True}, "sntp": {"server": "new.local"}}, "cloud": {"enable": cloud},
                  "ble": ble}
        routes = {"/shelly": {**GEN2_INFO, "mac": dev["mac"], "auth_en": password is not None},
                  "/rpc": rpc_by_method({"Shelly.GetConfig": config, **DIALOG_RESULTS})}
        async with FakeDevice(password=password, routes=routes) as device:
            dev["origin"] = device.origin
            answer = await mgr.refresh_settings(A, *([] if setting is None else [setting]))
        return answer, dev, [b["method"] if b else path for _m, path, _h, b in device.requests]

    return open_dialog


@pytest.mark.parametrize("password", [None, PASSWORD], ids=["open", "password"])
@pytest.mark.parametrize(("setting", "ble", "methods"), [
    *((setting, BLE_ON, []) for setting in ("name", "ntp", "aop", "eco", "debug_ws", "ap")),
    ("cloud", BLE_ON, ["Cloud.GetStatus"]),
    ("ble", BLE_ON, ["Script.List"]),
    (None, BLE_ON, ["Cloud.GetStatus", "Script.List"]),
    ("eco", BLE_AUTO, []),
    ("cloud", BLE_AUTO, ["Shelly.GetStatus"]),  # one status of all components instead of the cloud status
    ("ble", BLE_AUTO, ["Shelly.GetStatus", "Script.List"]),
    (None, BLE_AUTO, ["Shelly.GetStatus", "Script.List"]),
])
async def test_dialog_of_a_setting_reads_only_what_it_shows(dialog, password, setting, ble, methods):
    """Cloud and Bluetooth on: /shelly and Shelly.GetConfig always, the cloud status and the
    script list only for the dialog that shows them – 2 or 3 requests instead of 4, with a
    device password 3 or 5 instead of 7 (every RPC once more with the signature). Values not
    read are missing in the answer, stay as stored and do not count as read now."""
    answer, dev, asked = await dialog(setting, password, ble=ble, stored={"ble": shelly.AUTO if ble is BLE_AUTO else True})
    times = 2 if password else 1
    assert asked == ["/shelly"] + [m for m in ["Shelly.GetConfig", *methods] for _ in range(times)]
    assert answer["ntp"] == dev["ntp"] == "new.local" and answer["eco"] is True
    cloud_read = "Cloud.GetStatus" in methods or "Shelly.GetStatus" in methods
    ble_read = "Script.List" in methods
    assert ("cloud_connected" in answer, "ble_proxy" in answer) == (cloud_read, ble_read)
    assert (dev["cloud_connected"], dev["ble_proxy"]) == (cloud_read, ble_read)  # stored False, read True
    assert (dev["settings_at"] > READ_AT) is (cloud_read and ble_read)


async def test_dialog_takes_what_the_configuration_decides(dialog):
    """Cloud and Bluetooth off by Shelly.GetConfig: the values that depend on them end like
    after a full read, without a further request, so the read counts as complete."""
    answer, dev, asked = await dialog("eco", cloud=False, ble={"enable": False},
                                      stored={"cloud_connected": True, "ble_proxy": True, "ble_active": True})
    assert asked == ["/shelly", "Shelly.GetConfig"]
    for values in (answer, dev):
        assert (values["cloud"], values["cloud_connected"]) == (False, None)
        assert (values["ble"], values["ble_proxy"], values["ble_active"]) == (False, False, None)
    assert dev["settings_at"] > READ_AT


@pytest.mark.parametrize(("setting", "stored", "ble"), [
    ("eco", {"cloud": False, "cloud_connected": None}, BLE_ON),
    ("ntp", {"ble": False}, BLE_ON),
    ("cloud", {"ble": True}, BLE_AUTO),
], ids=["cloud", "bluetooth", "bluetooth automatic"])
async def test_dialog_reads_everything_after_a_switch_was_turned_on_meanwhile(dialog, setting, stored, ble):
    """Cloud or Bluetooth is on in another way than stored: the value that would be left out
    belongs to the old state, so everything is read instead of showing it."""
    answer, dev, asked = await dialog(setting, ble=ble, stored=stored)
    status = "Shelly.GetStatus" if ble is BLE_AUTO else "Cloud.GetStatus"
    assert asked[-3:] == ["Shelly.GetConfig", status, "Script.List"]
    for values in (answer, dev):
        assert values["cloud_connected"] is True and values["ble_proxy"] is True
        assert values["ble_active"] is (True if ble is BLE_AUTO else None)
    assert dev["settings_at"] > READ_AT


async def test_dialog_of_a_switch_turned_on_meanwhile_reads_only_its_own_value(dialog):
    """The cloud dialog finds the cloud on: its connection is read anyway, nothing more."""
    _answer, dev, asked = await dialog("cloud", stored={"cloud": False, "cloud_connected": None})
    assert asked == ["/shelly", "Shelly.GetConfig", "Cloud.GetStatus"] and dev["cloud_connected"] is True


@pytest.mark.parametrize("stored", [
    {"settings_error": {"message": "Device not reachable", "severity": "warning"}}, {"settings_at": None},
], ids=["last read failed", "never read"])
async def test_dialog_reads_everything_while_the_values_are_not_confirmed(dialog, stored):
    """After a failed read (or before the first one) any dialog reads everything: only then
    the error mark ends, otherwise values that were not read would count as confirmed."""
    answer, dev, asked = await dialog("eco", stored=stored)
    assert asked == ["/shelly", "Shelly.GetConfig", "Cloud.GetStatus", "Script.List"]
    assert answer["cloud_connected"] is dev["cloud_connected"] is True
    assert answer["ble_proxy"] is dev["ble_proxy"] is True
    assert "settings_error" not in dev and dev["settings_at"] > READ_AT


async def test_password_missing(session):
    """No stored password: the 401 is reported as such, nothing is retried."""
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}) as dev:
        with pytest.raises(shelly.AuthError, match="requires a password"):
            await shelly.restart(session, 2, dev.origin, None)
    assert len(dev.requests) == 1


async def test_wrong_password(session):
    """A wrong password is sent once; the second 401 ends the request."""
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}) as dev:
        with pytest.raises(shelly.AuthError, match="rejected the password"):
            await shelly.restart(session, 2, dev.origin, gen2_auth("wrong"))
    assert len(dev.requests) == 2 and dev.requests[1][2].startswith("Digest ")


@pytest.fixture
def short_block_wait(monkeypatch):
    """The wait after a 429 to a request without credentials, shortened for the tests."""
    monkeypatch.setattr(shelly, "AUTH_BLOCK_WAIT_S", 0.01)


async def test_429_before_credentials_waits_once(session, short_block_wait):
    """The short block of new sign-ins (429 to a request without credentials): one wait,
    the request is sent again without credentials, then signed once as usual."""
    unsigned = []

    def blocked(signed, _body):
        """Only the first request (without credentials) is blocked."""
        if not signed:
            unsigned.append(1)
        return not signed and len(unsigned) == 1

    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}, blocked=blocked) as dev:
        await shelly.restart(session, 2, dev.origin, gen2_auth())
    assert [h is not None for _m, _p, h, _b in dev.requests] == [False, False, True]


async def test_429_twice_before_credentials_raises_blocked(session, short_block_wait):
    """A 429 still there after the one wait: AuthBlockedError, and no password was sent."""
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}, blocked=lambda signed, _b: not signed) as dev:
        with pytest.raises(shelly.AuthBlockedError, match="temporarily blocks sign-ins"):
            await shelly.restart(session, 2, dev.origin, gen2_auth())
    assert [h for _m, _p, h, _b in dev.requests] == [None, None]


async def test_429_to_signed_request_is_not_repeated(session, monkeypatch):
    """A 429 to the signed request (the brute-force block): raised at once without a wait,
    the request is not repeated. The error is an AuthError (severity error, the run stops)."""
    monkeypatch.setattr(shelly, "AUTH_BLOCK_WAIT_S", 30)  # a wait would end the test by its time-out
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}, blocked=lambda signed, _b: signed) as dev:
        with pytest.raises(shelly.AuthBlockedError) as err:
            await asyncio.wait_for(shelly.restart(session, 2, dev.origin, gen2_auth()), 5)
    assert isinstance(err.value, shelly.AuthError)
    assert len(dev.requests) == 2 and dev.requests[1][2].startswith("Digest ")


async def test_429_without_credentials_is_an_ordinary_refusal(session, monkeypatch):
    """Without stored credentials a 429 is not a sign-in block (it can come from a busy
    endpoint, and the request may be a command): the general text, no second request."""
    monkeypatch.setattr(shelly, "AUTH_BLOCK_WAIT_S", 30)
    async with FakeDevice(routes={"/rpc": rpc(None)}, blocked=lambda _signed, _b: True) as dev:
        with pytest.raises(shelly.ShellyError, match=r"rejected the request \(HTTP 429\)") as err:
            await asyncio.wait_for(shelly.restart(session, 2, dev.origin, None), 5)
    assert not isinstance(err.value, shelly.AuthError) and len(dev.requests) == 1


@pytest.mark.parametrize(("config", "extended", "method"), [
    ({"cloud": {"enable": True}}, True, "Shelly.GetStatus"),  # battery and cloud from one request
    ({"cloud": {"enable": True}}, False, "Cloud.GetStatus"),
    ({}, True, "Sys.GetStatus"),
    ({"ble": {"enable": True}}, False, "Script.List"),
    ({"ble": {"rpc": {"enable": False}}}, False, "Script.List"),  # firmware 2.0+: Bluetooth automatic
    ({}, True, "Webhook.List"),
    ({}, True, "Schedule.List"),
])
async def test_block_during_an_optional_request_ends_the_settings_read(session, config, extended, method):
    """A sign-in block in an optional request of a settings read is raised (not taken
    for an unknown value): the device gets no further request in this read."""
    results = {"Shelly.GetConfig": {"sys": {"device": {"name": "Kitchen"}}, **config}, "Shelly.GetStatus": {},
               "Cloud.GetStatus": {}, "Sys.GetStatus": {}, "Script.List": {"scripts": []},
               "Webhook.List": {"hooks": []}, "Schedule.List": {"jobs": []}}
    blocked = lambda signed, body: signed and body["method"] == method
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc_by_method(results)}, blocked=blocked) as dev:
        with pytest.raises(shelly.AuthBlockedError):
            await shelly.read_settings(session, 2, dev.origin, "Plus1", gen2_auth(), extended=extended)
    assert dev.requests[-1][3]["method"] == method and dev.requests[-1][2] is not None


async def test_stored_ha1_of_another_device(session):
    """A stored HA1 of another device ID is never sent."""
    auth = shelly.DeviceAuth(gen=2, ha1=sha256(f"admin:other:{PASSWORD}"), realm="other")
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}) as dev:
        with pytest.raises(shelly.ShellyError, match="another device ID"):
            await shelly.restart(session, 2, dev.origin, auth)
    assert len(dev.requests) == 1


FORMER = "shellymini1pmg3-a8032ab12345"  # the same device under the renamed 2.2.0 ID (same MAC suffix)
MAC = "A8032AB12345"  # MAC address of GEN2_INFO as /shelly reports it (upper case)


@pytest.mark.parametrize(("answer", "expected", "realm"), [
    ({**GEN2_INFO, "auth_domain": REALM}, shelly.Protection(True, REALM, REALM, 2, MAC), REALM),
    ({**GEN2_INFO, "auth_domain": FORMER}, shelly.Protection(True, REALM, FORMER, 2, MAC), FORMER),
    ({**GEN2_INFO, "auth_en": False, "auth_domain": None}, shelly.Protection(False, REALM, None, 2, MAC), REALM),
    ({**GEN2_INFO, "auth_en": False, "auth_domain": FORMER}, shelly.Protection(False, REALM, FORMER, 2, MAC), REALM),
    ({**GEN2_INFO, "auth_domain": "a" * 51 + "-a8032ab12345"}, None, "a" * 51 + "-a8032ab12345"),  # 64 characters
    ({**GEN2_INFO, "auth_domain": "a" * 52 + "-a8032ab12345"}, None, REALM),  # 65: never shortened to fit
    ({**GEN2_INFO, "auth_domain": "shellymini1pmg3-a8032ab12346"}, None, REALM),  # another MAC
    ({**GEN2_INFO, "auth_domain": FORMER + "\n"}, None, REALM),
    ({**GEN2_INFO, "auth_domain": 12}, shelly.Protection(True, REALM, None, 2, MAC), REALM),
    ({**GEN2_INFO, "id": "", "auth_domain": FORMER}, shelly.Protection(True, None, FORMER, 2, MAC), None),
    ({"type": "SHSW-1", "auth": True, "auth_domain": FORMER}, shelly.Protection(True, gen=1), None),  # Gen1
])
async def test_protection_status_reports_id_and_auth_domain(session, answer, expected, realm):
    """/shelly gives the protection, the Gen2+ device ID (an empty one is None), the
    auth domain as sent, the generation and the MAC address (upper case); realm is the auth domain only for a valid one of the same MAC
    suffix while the protection is on, else the device ID."""
    async with FakeDevice(password=PASSWORD, routes={"/shelly": answer}) as dev:
        state = await shelly.protection_status(session, dev.origin)
    assert expected is None or state == expected
    assert state.realm == realm and dev.requests == [("GET", "/shelly", None, None)]


@pytest.mark.parametrize(("device_id", "known_id", "mac", "same"), [
    (REALM, REALM, None, True),
    (REALM, FORMER, None, True),                              # 2.2.0 rename: the MAC suffix stays
    (REALM, "shellyplus1-ffffffffffff", None, False),         # another Shelly at the address
    (REALM, None, "A8:03:2A:B1:23:45", True),                 # no known ID: the MAC decides
    (REALM, None, "FF:FF:FF:FF:FF:FF", False),
    (REALM, "shellyplus1-ffffffffffff", "A8032AB12345", True),  # the known MAC matches
    (REALM, None, None, True),                                # nothing known to compare with
    (None, REALM, None, False),
])
def test_protection_same_device(device_id, known_id, mac, same):
    """A live device ID belongs to the known device if its MAC suffix equals that of the
    known ID or the known MAC (case ignored)."""
    assert shelly.Protection(True, device_id).same_device(known_id, mac) is same


async def test_password_bound_to_the_former_id_answers_its_challenge(session):
    """A Shelly whose password stays bound to the 2.2.0 ID challenges with that realm: an
    HA1 built from Protection.realm signs the request, one bound to the device ID is
    never sent."""
    routes = {"/shelly": {**GEN2_INFO, "auth_domain": FORMER}, "/rpc": rpc(None)}
    async with FakeDevice(password=PASSWORD, routes=routes, realm=FORMER) as dev:
        realm = (await shelly.protection_status(session, dev.origin)).realm
        assert realm == FORMER
        await shelly.restart(session, 2, dev.origin, shelly.DeviceAuth(
            gen=2, ha1=sha256(f"admin:{realm}:{PASSWORD}"), realm=realm))
        assert dev.requests[-1][2] is not None and f'realm="{FORMER}"' in dev.requests[-1][2]
        sent = len(dev.requests)
        with pytest.raises(shelly.ShellyError, match="another device ID"):
            await shelly.restart(session, 2, dev.origin, shelly.DeviceAuth(
                gen=2, ha1=sha256(f"admin:{REALM}:{PASSWORD}"), realm=REALM))
    assert [h for _m, _p, h, _b in dev.requests[sent:]] == [None]


@pytest.mark.parametrize("challenge", [
    f'Digest qop="auth", realm="{REALM}", nonce="1", algorithm=MD5',  # weaker algorithm
    'Basic realm="shelly"',  # would carry the plain password
    f'Digest qop="auth-int", realm="{REALM}", nonce="1", algorithm=SHA-256',  # no "auth" quality of protection
    'Digest qop="auth", nonce="1", algorithm=SHA-256',  # no realm
])
async def test_gen2_no_authentication_downgrade(session, challenge):
    """A Gen2+ challenge other than Digest SHA-256 with realm, nonce and qop auth is
    refused; the password never leaves the app."""
    async with FakeDevice(password=PASSWORD, routes={"/rpc": rpc(None)}, challenge=challenge) as dev:
        with pytest.raises(shelly.ShellyError, match="authentication request"):
            await shelly.restart(session, 2, dev.origin, gen2_auth())
    assert [h for _m, _p, h, _b in dev.requests] == [None]


async def test_gen1_basic_auth_and_query(session):
    """Gen1: settings are written as query parameters (encoded), the challenge is
    answered with Basic; a Digest challenge is refused for Gen1."""
    async with FakeDevice(gen=1, password=PASSWORD, routes={"/settings": {"name": "x"}}) as dev:
        await shelly.write_settings(session, 1, dev.origin, {"name": "Küche & Flur", "eco": True},
                                    shelly.DeviceAuth(gen=1, password=PASSWORD))
    _m, path, header, _b = dev.requests[1]
    assert path == "/settings?name=K%C3%BCche+%26+Flur&eco_mode_enabled=true"
    assert header == "Basic " + base64.b64encode(b"admin:pw-1").decode()
    challenge = f'Digest qop="auth", realm="{REALM}", nonce="1", algorithm=SHA-256'
    async with FakeDevice(gen=1, password=PASSWORD, routes={"/settings": {}}, challenge=challenge) as dev:
        with pytest.raises(shelly.ShellyError, match="Unexpected authentication request"):
            await shelly.read_settings(session, 1, dev.origin, "SHSW-1", shelly.DeviceAuth(gen=1, password=PASSWORD))
    assert len(dev.requests) == 1


async def test_gen1_basic_auth_uses_the_user_name(session):
    """Gen1 Basic Auth carries the user name of the credentials: a device with another
    user name than "admin" accepts it and refuses the default name."""
    async with FakeDevice(gen=1, password=PASSWORD, user="ops-1", routes={"/settings": {"name": "x"}}) as dev:
        await shelly.read_settings(session, 1, dev.origin, "SHSW-1", shelly.DeviceAuth(gen=1, password=PASSWORD,
                                                                                         user="ops-1"))
        assert dev.requests[-1][2] == "Basic " + base64.b64encode(b"ops-1:pw-1").decode()
        with pytest.raises(shelly.AuthError, match="rejected the password"):
            await shelly.read_settings(session, 1, dev.origin, "SHSW-1", shelly.DeviceAuth(gen=1, password=PASSWORD))


async def test_gen1_protection_sends_the_user_name(session):
    """Gen1 /settings/login gets the user name of the new credentials; the device's
    answer reports it back, disabling sends no name."""
    device = FakeGen1()
    async with FakeDevice(gen=1, routes={"*": gen1_http(device)}) as dev:
        new = shelly.DeviceAuth(gen=1, password="Secret-77", user="ops-1")
        await shelly.set_protection(session, 1, dev.origin, None, new)
        assert device.settings["login"] == {"enabled": True, "username": "ops-1", "password": "Secret-77"}
        await shelly.set_protection(session, 1, dev.origin, None, None, new)
    assert dev.requests[0][1] == "/settings/login?enabled=1&username=ops-1&password=Secret-77"
    assert dev.requests[-1][1] == "/settings/login?enabled=0"
    assert device.settings["login"]["enabled"] is False


async def test_gen1_protection_with_another_reported_user_name_raises(session):
    """A Gen1 answer that reports another user name than the one sent (e.g. a firmware
    that shortens it) raises and names it; the password is not part of the message."""
    device = FakeGen1(max_user=5)
    async with FakeDevice(gen=1, routes={"*": gen1_http(device)}) as dev:
        new = shelly.DeviceAuth(gen=1, password="Secret-77", user="operator")
        with pytest.raises(shelly.ShellyError, match="reports the user name “opera” instead") as err:
            await shelly.set_protection(session, 1, dev.origin, None, new)
    assert "Secret-77" not in str(err.value)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_are_never_followed(session, status):
    """A redirect could lead out of the LAN: the target never gets a request, for
    GET (device info) and POST (RPC) alike; the error names the status, not the target."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO, "/rpc": rpc(None)}) as target:
        def moved(_request, _body):
            return web.Response(status=status, headers={"Location": target.origin + "/shelly"})

        async with FakeDevice(routes={"/shelly": moved, "/rpc": moved}) as dev:
            text = rf"answered with a redirect \(HTTP {status}\) – redirects are not followed"
            with pytest.raises(shelly.ShellyError, match=text) as err:
                await shelly.device_info(session, dev.origin)
            assert type(err.value) is shelly.ShellyError and target.origin not in str(err.value)
            with pytest.raises(shelly.ShellyError, match=text):
                await shelly.restart(session, 2, dev.origin)
        assert target.requests == []
    assert len(dev.requests) == 2


@pytest.mark.parametrize("location", ["https://{host}/shelly", "HTTPS://{host}/rpc", " wss://{host}/rpc"])
async def test_redirect_to_https_is_named(session, location):
    """A Shelly that sends plain HTTP to HTTPS (Enhanced Security) raises
    HttpsRequiredError for GET and POST; the redirect is not followed and its target
    is not part of the message."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO, "/rpc": rpc(None)}) as target:
        host = target.origin.removeprefix("http://")

        def moved(_request, _body):
            return web.Response(status=301, headers={"Location": location.format(host=host)})

        async with FakeDevice(routes={"/shelly": moved, "/rpc": moved}) as dev:
            with pytest.raises(shelly.HttpsRequiredError, match="requires HTTPS") as err:
                await shelly.device_info(session, dev.origin)
            assert str(err.value) == shelly.HTTPS_REQUIRED and host not in str(err.value)
            with pytest.raises(shelly.HttpsRequiredError):
                await shelly.restart(session, 2, dev.origin)
            with pytest.raises(shelly.HttpsRequiredError):  # Try again: before "No device information"
                await shelly.answers(session, dev.origin)
        assert target.requests == []
    assert len(dev.requests) == 3


# ---- Devices with an https origin (certificate pin)


@pytest.fixture
def device_certificate(make_certificate):
    """The certificate the HTTPS test device presents."""
    return make_certificate("shellyplus1-a8032ab12345")


@pytest.fixture
def other_certificate(make_certificate):
    """Another certificate (the one trusted before a device's certificate changed)."""
    return make_certificate("shellyplus1-other")


def test_ssl_parameter_of_an_origin():
    """http: True (unchanged); https: the pinned FingerprintSet; no pin:
    CertificateUntrustedError; another scheme: refused."""
    assert shelly.ssl_for("http://192.168.1.10:80") is True
    with pytest.raises(shelly.CertificateUntrustedError) as err:
        shelly.ssl_for("https://192.168.1.10:443")
    assert str(err.value) == shelly.CERT_UNTRUSTED
    device_tls.set_pins({"https://192.168.1.10:443": bytes(32)})
    assert shelly.ssl_for("https://192.168.1.10:443") is device_tls.pin_for("https://192.168.1.10:443")
    assert shelly.ssl_for("http://192.168.1.10:80") is True
    with pytest.raises(shelly.ShellyError, match="^Invalid device address$"):
        shelly.ssl_for("ftp://192.168.1.10")


def test_certificate_errors_are_no_connection_errors():
    """Both certificate errors are ShellyErrors, never OSError or aiohttp.ClientError
    (those read as "not reachable")."""
    for kind in (shelly.CertificateUntrustedError, shelly.CertificateChangedError):
        assert issubclass(kind, shelly.ShellyError)
        assert not issubclass(kind, (OSError, aiohttp.ClientError, shelly.HttpsRequiredError))


async def test_https_device_is_reached_with_its_pin(session, device_certificate):
    """The pinned self-signed certificate is accepted (no CA, no host name check): GET
    and POST, Digest authentication over the same connection setup."""
    routes = {"/shelly": GEN2_INFO, "/rpc": rpc({"restart_required": False})}
    async with FakeDevice(password=PASSWORD, routes=routes, ssl=device_certificate.server_context()) as dev:
        assert dev.origin.startswith("https://127.0.0.1:")
        device_tls.set_pins({dev.origin: device_certificate.sha256})
        assert (await shelly.device_info(session, dev.origin))["version"] == "1.3.3"
        await shelly.restart(session, 2, dev.origin, gen2_auth())
    assert [(m, p) for m, p, _h, _b in dev.requests] == [("GET", "/shelly"), ("POST", "/rpc"), ("POST", "/rpc")]
    assert dev.requests[2][2].startswith("Digest ")


async def test_https_device_with_another_certificate(session, device_certificate, other_certificate):
    """A certificate other than the pinned one: CertificateChangedError with the
    presented SHA-256; nothing reaches the device (dropped after the handshake)."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO, "/rpc": rpc(None)},
                          ssl=device_certificate.server_context()) as dev:
        device_tls.set_pins({dev.origin: other_certificate.sha256})
        with pytest.raises(shelly.CertificateChangedError) as err:
            await shelly.device_info(session, dev.origin)
        assert str(err.value) == shelly.CERT_CHANGED and err.value.presented == device_certificate.sha256
        assert err.value.__cause__ is None and err.value.__suppress_context__
        with pytest.raises(shelly.CertificateChangedError):
            await shelly.restart(session, 2, dev.origin, gen2_auth())
        with pytest.raises(shelly.CertificateChangedError):
            await shelly.answers(session, dev.origin)
    assert dev.requests == []


class NoSession:
    """A session that must never be used (a request would be a connection)."""

    def request(self, *_args, **_kwargs):
        raise AssertionError("no request may be made")


async def test_https_device_without_a_pin_is_not_contacted(device_certificate):
    """No pin for an https origin: CertificateUntrustedError before any connection is
    opened (the session is never asked); also for a device that is not there."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO}, ssl=device_certificate.server_context()) as dev:
        for call in (shelly.device_info(NoSession(), dev.origin), shelly.answers(NoSession(), dev.origin),
                     shelly.device_rpc(NoSession(), dev.origin, "Shelly.GetStatus"),
                     shelly.restart(NoSession(), 2, "https://192.168.1.10:443")):
            with pytest.raises(shelly.CertificateUntrustedError, match="certificate is not trusted yet"):
                await call
        device_tls.set_pins({"https://127.0.0.1:1": device_certificate.sha256})  # a pin of another origin
        with pytest.raises(shelly.CertificateUntrustedError):
            await shelly.device_info(NoSession(), dev.origin)
    assert dev.requests == []


@pytest.mark.parametrize("location", ["https://{host}/shelly", "http://{host}/shelly", "/elsewhere"])
async def test_https_device_redirects_are_never_followed(session, device_certificate, location):
    """Over https a redirect is refused like over http, also one to HTTPS (no
    HttpsRequiredError: the device is reached over HTTPS already); the target never
    gets a request and is not in the text."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO, "/rpc": rpc(None)}) as target:
        host = target.origin.partition("://")[2]

        def moved(_request, _body):
            return web.Response(status=302, headers={"Location": location.format(host=host)})

        async with FakeDevice(routes={"/shelly": moved, "/rpc": moved}, ssl=device_certificate.server_context()) as dev:
            device_tls.set_pins({dev.origin: device_certificate.sha256})
            for call in (shelly.device_info(session, dev.origin), shelly.restart(session, 2, dev.origin)):
                with pytest.raises(shelly.ShellyError, match=r"redirect \(HTTP 302\) – redirects are not followed") as err:
                    await call
                assert type(err.value) is shelly.ShellyError and host not in str(err.value)
        assert target.requests == []
    assert len(dev.requests) == 2


async def test_redirect_is_never_an_answer(session):
    """A redirect without a target gets the general text; a redirect whose body is a
    JSON object is not taken as the device's answer."""
    no_target = web.Response(status=302)
    with_body = web.json_response(GEN2_INFO, status=301, headers={"Location": "/elsewhere"})
    async with FakeDevice(routes={"/shelly": no_target, "/rpc": with_body}) as dev:
        with pytest.raises(shelly.ShellyError, match=r"redirect \(HTTP 302\)") as err:
            await shelly.device_info(session, dev.origin)
        assert not isinstance(err.value, shelly.HttpsRequiredError)
        with pytest.raises(shelly.ShellyError, match=r"redirect \(HTTP 301\)"):
            await shelly.device_rpc(session, dev.origin, "Shelly.GetDeviceInfo")


async def test_answer_size_limit(session):
    """An answer up to MAX_DEVICE_BODY is read, a larger one is refused."""
    limit = shelly.MAX_DEVICE_BODY
    payload = json.dumps(GEN2_INFO)
    fits = web.Response(body=payload.encode().ljust(limit), content_type="application/json")
    async with FakeDevice(routes={"/shelly": fits}) as dev:
        assert (await shelly.device_info(session, dev.origin))["version"] == "1.3.3"
    too_large = web.Response(body=payload.encode().ljust(limit + 1), content_type="application/json")
    async with FakeDevice(routes={"/shelly": too_large}) as dev:
        with pytest.raises(shelly.ShellyError, match="too large"):
            await shelly.device_info(session, dev.origin)


@pytest.mark.parametrize(("answer", "error", "text"), [
    (web.Response(status=404, text="Not Found"), shelly.UnsupportedError, "Not supported by this device"),
    (web.Response(status=500, text="Internal error"), shelly.ShellyError, r"rejected the request \(HTTP 500\)"),
    (web.Response(text="<html>not json</html>"), shelly.ShellyError, "Invalid response"),
    (web.json_response([1, 2]), shelly.ShellyError, "Invalid response"),
])
async def test_get_errors(session, answer, error, text):
    """HTTP errors and unusable answers of a GET become clear device errors."""
    async with FakeDevice(gen=1, routes={"/settings": answer}) as dev:
        with pytest.raises(error, match=text):
            await shelly.device_get(session, dev.origin, "/settings")


@pytest.mark.parametrize(("status", "answer", "error", "text"), [
    (404, {"id": 1, "error": {"code": 404, "message": "No handler for Foo.Bar"}}, shelly.UnsupportedError,
     r"Not supported by this device \(Foo.Bar\)"),
    (500, {"id": 1, "error": {"code": -103, "message": "Invalid argument 'id'"}}, shelly.ShellyError,
     r"^Device reports: Invalid argument 'id' \(code -103\)$"),
    (200, {"id": 1, "error": {"code": -114, "message": "Busy"}}, shelly.ShellyError, r"^Device reports: Busy \(code -114\)$"),
    (200, {"id": 1, "error": {"code": -113}}, shelly.ShellyError, r"^Device reports: code -113$"),
    (200, {"id": 1, "error": "out of memory"}, shelly.ShellyError, "^Device reports: out of memory$"),
    (200, {"id": 1, "error": {"code": -103, "message": "bad\nforged line\x1b[31m"}}, shelly.ShellyError,
     r"^Device reports: badforged line\[31m \(code -103\)$"),
    (200, {"id": 1, "error": {"code": -104, "message": "-104: Timed out"}}, shelly.ShellyError,
     r"^Device reports: Timed out \(code -104\)$"),
    (404, None, shelly.UnsupportedError, r"Not supported by this device \(Foo.Bar\)"),
    (404, {"code": 404, "message": "No handler for Foo.Bar"}, shelly.UnsupportedError,
     r"Not supported by this device \(Foo.Bar\)"),
    (404, {"id": 1, "error": {"code": -105, "message": "No such script"}}, shelly.DeviceError,
     r"^Device reports: No such script \(code -105\)$"),
    (500, None, shelly.ShellyError, r"rejected the request \(HTTP 500\)"),
    (200, None, shelly.ShellyError, "Invalid response"),
])
async def test_rpc_errors(session, status, answer, error, text):
    """RPC errors carry the device's message with its code, not the raw error object (also
    with an HTTP error status); a missing handler – also an HTTP 404 without an RPC error
    object – means the device lacks the feature."""
    response = web.json_response(answer, status=status) if answer else web.Response(status=status, text="oops")
    async with FakeDevice(routes={"/rpc": response}) as dev:
        with pytest.raises(error, match=text):
            await shelly.device_rpc(session, dev.origin, "Foo.Bar")


@pytest.mark.parametrize(("error", "text"), [
    ({"code": -104, "message": "-104: Timed out"}, "Timed out (code -104)"),
    ({"code": -104, "message": "-104:Timed out"}, "Timed out (code -104)"),
    ({"code": -104, "message": "-104:"}, "code -104"),
    ({"code": -114, "message": "-1: Connection error: -14"}, "-1: Connection error: -14 (code -114)"),
    ({"code": -104, "message": "-1040: Timed out"}, "-1040: Timed out (code -104)"),
    ({"code": -104, "message": "Timed out -104: x"}, "Timed out -104: x (code -104)"),
    ({"code": 104, "message": "-104: Timed out"}, "-104: Timed out (code 104)"),
])
def test_device_error_shows_the_code_once(error, text):
    """A message that starts with its own code loses that prefix; another number or a code
    elsewhere in the text stays."""
    assert shelly.device_error(error) == text


async def test_rpc_result_shapes(session):
    """A result that is no object is an empty answer; a missing feature is
    "unsupported" for the callers (Wi-Fi signal of a device without Wi-Fi)."""
    async with FakeDevice(routes={"/rpc": rpc(None)}) as dev:
        assert await shelly.device_rpc(session, dev.origin, "Shelly.Reboot") == {}
    async with FakeDevice(routes={"/rpc": rpc_by_method({})}) as dev:
        assert await shelly.wifi_signal(session, 2, dev.origin) is None


async def test_network_error_of_a_password_change_carries_no_secret(session):
    """Gen1 sends the new password in the query: a broken answer (aiohttp names the
    URL in such errors) is reported without the URL."""
    def garbage(request, _body):
        request.transport.write(b"HTTP/1.1 999999 Broken\r\nContent-Length: x\r\n\r\n")  # no valid HTTP answer
        request.transport.close()
        return web.Response()

    async with FakeDevice(gen=1, routes={"/settings/login": garbage}) as dev:
        with pytest.raises(shelly.ShellyError, match="Device not reachable") as err:
            await shelly.set_protection(session, 1, dev.origin, None, shelly.DeviceAuth(gen=1, password="Secret-77"))
    assert "Secret-77" not in str(err.value) and "login" not in str(err.value)
    assert dev.requests[0][1].endswith("password=Secret-77")  # the device got it, the message does not


# ---------------------------------------------------------------- Backups: Gen1 write-back over HTTP


def gen1_http(device, refuse_writes=False):
    """Route of every path: the in-memory FakeGen1 behind real HTTP (query pairs in
    their order, repeated names kept); a refused value is HTTP 400, a missing
    endpoint 404. refuse_writes: every request with parameters is answered 401 –
    the password works for reading only."""
    async def answer(request, _body):
        pairs = list(request.query.items())
        if refuse_writes and pairs:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="shelly1"'})
        try:
            return await device.get(request.path, pairs)
        except shelly.UnsupportedError:
            return web.Response(status=404, text="Not Found")
        except shelly.ShellyError:
            return web.Response(status=400, text="Bad request")
    return answer


async def test_gen1_restore_over_http(session):
    """A Gen1 backup read and written back with the password over HTTP: endpoint by
    endpoint, lists as comma text, the action addresses as repeated urls[]."""
    device = FakeGen1()
    async with FakeDevice(gen=1, password=PASSWORD, routes={"*": gen1_http(device)}) as dev:
        target = shelly_backup.Target(session, 1, dev.origin, shelly.DeviceAuth(gen=1, password=PASSWORD))
        backup = await shelly_backup.read(target)
        device.settings["relays"][0].update(default_state="on", schedule_rules=[])
        device.settings["led_status_disable"] = True
        device.actions["out_on_url"][0] = {"index": 0, "urls": ["http://192.168.1.2/on"], "enabled": True}
        backup["actions"]["out_on_url"][0] = {"index": 0, "urls": ["http://192.168.1.3/a", "http://192.168.1.3/b"],
                                              "enabled": True}
        dev.requests.clear()
        result = await shelly_backup.restore(target, backup, ["settings", "actions"], lambda _s: None)
    assert [p["open"] for p in result["parts"]] == [[], []] and result["confirmed"] is True
    assert device.settings["relays"][0]["schedule_rules"] == ["0700-0123456-on"]
    assert device.actions["out_on_url"][0]["urls"] == ["http://192.168.1.3/a", "http://192.168.1.3/b"]
    written = [path for _m, path, header, _b in dev.requests if header and "?" in path]
    assert "/settings/relay/0?default_state=off&schedule_rules=0700-0123456-on" in written
    assert "/settings?led_status_disable=false" in written
    assert ("/settings/actions?index=0&name=out_on_url&enabled=true"
            "&urls%5B%5D=http://192.168.1.3/a&urls%5B%5D=http://192.168.1.3/b") in written


async def test_gen1_refused_values_are_written_one_by_one(session):
    """An endpoint that refuses its values is written again value by value: the
    others are applied, the refused ones are named with the device's answer, a
    value without a query form is never sent."""
    device = FakeGen1()
    device.settings.update(bad=1, grid=[[1, 2]])
    device.settings["relays"][0]["bad"] = 1
    async with FakeDevice(gen=1, routes={"*": gen1_http(device)}) as dev:
        target = shelly_backup.Target(session, 1, dev.origin, None)
        backup = await shelly_backup.read(target)
        device.settings.update(bad=2, grid=[[3]], led_status_disable=True)
        device.settings["relays"][0]["bad"] = 2
        dev.requests.clear()
        result = await shelly_backup.restore(target, backup, ["settings"], lambda _s: None)
    errors = {o["key"]: o["error"] for o in result["parts"][0]["open"]}
    assert errors == {"bad": "Shelly rejected the request (HTTP 400)",
                      "relays.0 · bad": "Shelly rejected the request (HTTP 400)",
                      "grid": "This value cannot be written to a Gen1 device"}
    assert device.settings["led_status_disable"] is False
    written = [path for _m, path, _h, _b in dev.requests if "?" in path]
    assert written == ["/settings?led_status_disable=false&bad=1", "/settings?led_status_disable=false",
                       "/settings?bad=1", "/settings/relay/0?bad=1"]


async def test_gen1_restore_stops_when_the_password_is_refused(session):
    """A password refused while writing ends the restore at once (no value by value)."""
    device = FakeGen1()
    routes = {"*": gen1_http(device, refuse_writes=True)}
    async with FakeDevice(gen=1, password=PASSWORD, routes=routes) as dev:
        target = shelly_backup.Target(session, 1, dev.origin, shelly.DeviceAuth(gen=1, password=PASSWORD))
        backup = await shelly_backup.read(target)
        device.settings["led_status_disable"] = True
        device.settings["relays"][0]["default_state"] = "on"
        with pytest.raises(shelly.AuthError, match="rejected the password"):
            await shelly_backup.restore(target, backup, ["settings"], lambda _s: None)
    assert len([path for _m, path, _h, _b in dev.requests if "?" in path]) == 2  # one write and its retry


@pytest.mark.parametrize("connects", [False, True], ids=["no-connection", "no-answer"])
async def test_device_restore_command_without_connection_is_not_sent(session, monkeypatch, connects):
    """Restore of a device backup over the real transport: a connection to the device that
    is not made within the connection limit of DEVICE_TIMEOUT means Sys.RestoreBackup was
    never sent (NATIVE_NOT_SENT, no wait); a connection without an answer within the time
    limit is a sent command, the wait for the restart follows."""
    limit = shelly.DEVICE_TIMEOUT
    assert limit.total and limit.sock_connect and limit.sock_connect < limit.total
    monkeypatch.setattr(shelly, "DEVICE_TIMEOUT", aiohttp.ClientTimeout(total=limit.total / 50,
                                                                        sock_connect=limit.sock_connect / 50))
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.3)
    held = []

    async def silent(reader, writer):
        held.append(writer)
        await reader.read(65536)  # the request; no answer follows

    async def never(*_args, **_kwargs):
        await asyncio.sleep(60)  # the connection is never made (no socket is opened)

    if not connects:
        monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", never)
    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    steps = []
    try:
        target = shelly_backup.Target(session, 2, f"http://127.0.0.1:{port}", None)
        outcome = await shelly_backup.native_restore(target, "k", steps.append)
    finally:
        for writer in held:
            writer.close()
        server.close()
        await server.wait_closed()
    if connects:
        assert outcome == (shelly_backup.NATIVE_UNCONFIRMED, False) and steps == [shelly_backup.NATIVE_WAIT]
    else:
        assert outcome == (shelly_backup.NATIVE_NOT_SENT, True) and steps == [] and not held


def restore_device(restarts, disconnect, lost, uptime):
    """Routes of a device for native_restore over HTTP. Sys.RestoreBackup is answered, or
    with disconnect the connection closes without an answer (aiohttp: ServerDisconnectedError);
    restarts: the command restarts the device (its uptime counts from then), else it keeps
    running with an uptime of 100000 s. The first lost requests of /shelly after the command
    fail with HTTP 500 (a restart, or a request lost on weak Wi-Fi). uptime False: Sys.GetStatus
    asks for a password the app does not have (the restored setup carries another one)."""
    loop = asyncio.get_running_loop()
    state = {"since": None, "lost": lost}

    def shelly_info(_request, _body):
        if state["lost"]:
            state["lost"] -= 1
            return web.Response(status=500, text="Internal Server Error")
        return GEN2_INFO

    def answer(request, body):
        if body["method"] == "Sys.RestoreBackup":
            if restarts:
                state["since"] = loop.time()
            if disconnect:
                request.transport.close()
            return {"id": body["id"], "src": REALM, "result": None}
        assert body["method"] == "Sys.GetStatus"
        if uptime is False:
            return web.Response(status=401, headers={"WWW-Authenticate": f'Digest qop="auth", realm="{REALM}", '
                                                     'nonce="1", algorithm=SHA-256'})
        seconds = 100000 if state["since"] is None else loop.time() - state["since"]
        return {"id": body["id"], "src": REALM, "result": {"uptime": seconds, "backup": {}}}

    return {"/shelly": shelly_info, "/rpc": answer}


@pytest.mark.parametrize(("restarts", "disconnect", "lost", "uptime", "expected"), [
    (False, False, 1, True, shelly_backup.NATIVE_UNCONFIRMED),   # one /shelly lost, the uptime shows no restart
    (False, True, 0, True, shelly_backup.NATIVE_UNCONFIRMED),    # connection closed, the device kept running
    (False, False, 1, False, shelly_backup.NATIVE_CONFIRMED),    # no uptime to tell: the lost answer counts
    (True, True, 3, True, shelly_backup.NATIVE_CONFIRMED),       # restarted: away for a while, short uptime
    (True, False, 0, True, shelly_backup.NATIVE_CONFIRMED),      # restarted, answers again at once
    (True, True, 2, False, shelly_backup.NATIVE_CONFIRMED),      # restarted with another password
], ids=["lost-request", "disconnected", "lost-request-no-uptime", "restart", "quick-restart",
        "restart-new-password"])
async def test_device_restore_is_confirmed_by_the_uptime_while_it_can_be_asked(
        session, monkeypatch, restarts, disconnect, lost, uptime, expected):
    """Restore of a device backup over the real transport: a /shelly request that fails once
    or a connection that closes without an answer to Sys.RestoreBackup is no restart while
    the device reports an uptime longer than the time since the command; only a short uptime
    confirms it then. Once the uptime cannot be asked, such a sign counts as the restart."""
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.3)
    async with FakeDevice(routes=restore_device(restarts, disconnect, lost, uptime)) as dev:
        target = shelly_backup.Target(session, 2, dev.origin, None)
        outcome = await shelly_backup.native_restore(target, "k", lambda _step: None)
    assert outcome == (expected, True)
    methods = [body["method"] for _m, path, _h, body in dev.requests if path == "/rpc"]
    assert methods[0] == "Sys.RestoreBackup" and "Sys.GetStatus" in methods


@pytest.mark.parametrize("loss", ["timeout", "disconnect", "error"])
async def test_device_restore_lost_uptime_requests_are_asked_again(session, monkeypatch, loss):
    """Restore of a device backup over the real transport on weak Wi-Fi: the command is sent,
    one /shelly request after it fails and the first two Sys.GetStatus requests are lost (no
    answer in time, a closed connection or an HTTP error). The device kept running: the
    uptime is asked again until it answers, and its long uptime leaves the restore not
    confirmed – a lost request never stands in for a restart."""
    monkeypatch.setattr(shelly, "DEVICE_TIMEOUT", aiohttp.ClientTimeout(total=0.2, sock_connect=0.2))
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 1.5)
    routes = restore_device(restarts=False, disconnect=False, lost=1, uptime=True)
    answer, state = routes["/rpc"], {"lost": 2}

    async def lossy(request, body):
        if body["method"] == "Sys.GetStatus" and state["lost"]:
            state["lost"] -= 1
            if loss == "timeout":
                await asyncio.sleep(0.5)  # longer than the time limit of the request
            elif loss == "disconnect":
                request.transport.close()
            else:
                return web.Response(status=500, text="Internal Server Error")
        return answer(request, body)

    routes["/rpc"] = lossy
    async with FakeDevice(routes=routes) as dev:
        target = shelly_backup.Target(session, 2, dev.origin, None)
        outcome = await shelly_backup.native_restore(target, "k", lambda _step: None)
    assert outcome == (shelly_backup.NATIVE_UNCONFIRMED, True)
    methods = [body["method"] for _m, path, _h, body in dev.requests if path == "/rpc"]
    assert methods[0] == "Sys.RestoreBackup" and methods.count("Sys.GetStatus") > 2 and state["lost"] == 0


def upload_device(limit, status=413):
    """Device of a backup upload over HTTP: a request body above limit bytes is refused with
    status and no RPC error object (the real device sends no JSON then); otherwise
    Sys.UploadBackup is answered like the device (offset 0 starts anew, the manifest with
    the final block). received: the uploaded bytes; blocks: the size of every block sent."""
    received, blocks = bytearray(), []

    def answer(request, body):
        blocks.append(len(base64.b64decode(body["params"]["data"])))
        if request.content_length > limit:
            return web.Response(status=status, text="Payload Too Large")
        if body["params"]["offset"] == 0:
            received.clear()
        assert body["params"]["offset"] == len(received)
        received.extend(base64.b64decode(body["params"]["data"]))
        manifest = {"model": "S3PL-00112EU", "app_name": "PlugSG3", "encrypt": True}
        return {"id": body["id"], "src": REALM, "result": {"manifest": manifest} if body["params"]["final"] else {}}

    return FakeDevice(routes={"/rpc": answer}), received, blocks


@pytest.mark.parametrize(("limit", "used"), [(9000, 6144), (5000, 3072), (3000, 1536), (1500, 768)])
async def test_device_backup_upload_halves_blocks_the_device_refuses_as_too_large(session, limit, used):
    """Upload of a device backup over the real transport to a device with a body limit: a
    block refused with HTTP 413 starts the upload anew from offset 0 in blocks of half the
    size (6144, 3072, 1536, 768 bytes); the whole backup arrives in the first size that
    fits, and that size is returned with the manifest."""
    blob = bytes(range(256)) * 80  # 20480 bytes: several blocks of every size
    dev, received, blocks = upload_device(limit)
    async with dev:
        target = shelly_backup.Target(session, 2, dev.origin, None)
        manifest, block = await shelly_backup.native_upload(target, blob)
    assert block == used and bytes(received) == blob and manifest["model"] == "S3PL-00112EU"
    refused = [size for size in (6144, 3072, 1536, 768) if size > used]
    sizes = [min(used, len(blob) - offset) for offset in range(0, len(blob), used)]
    assert blocks == refused + sizes  # one refused block per larger size, then the whole backup


@pytest.mark.parametrize(("limit", "status", "sent"), [(1000, 413, [6144, 3072, 1536, 768]), (5000, 500, [6144])])
async def test_device_backup_upload_fails_below_the_smallest_block_or_for_another_status(session, limit, status, sent):
    """A device that refuses even a block of NATIVE_UPLOAD_MIN bytes as too large, or that
    refuses a block with another HTTP status, stops the upload with its refusal (another
    status is not retried); nothing arrives."""
    dev, received, blocks = upload_device(limit, status)
    async with dev:
        target = shelly_backup.Target(session, 2, dev.origin, None)
        with pytest.raises(shelly.RejectedError, match=rf"^Shelly rejected the request \(HTTP {status}\)$") as err:
            await shelly_backup.native_upload(target, bytes(20480))
    assert err.value.status == status and blocks == sent and not received


async def test_connection_timeout_names_only_the_origin(session, monkeypatch):
    """A request whose connection is not made in time raises aiohttp's ConnectionTimeoutError
    without the path or query: a Gen1 action written with credentials in its address never
    reaches status messages or the event log."""
    monkeypatch.setattr(shelly, "DEVICE_TIMEOUT", aiohttp.ClientTimeout(total=0.6, sock_connect=0.2))

    async def never(*_args, **_kwargs):
        await asyncio.sleep(60)  # the connection is never made (no socket is opened)

    monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", never)
    target = shelly_backup.Target(session, 1, "http://127.0.0.1:8099", None)
    params = [("index", "0"), ("name", "btn_on_url"), ("urls[]", "http://admin:Secr3t@10.0.0.40/relay/0?turn=on")]
    with pytest.raises(aiohttp.ConnectionTimeoutError) as caught:
        await target.get("/settings/actions", params)
    assert shelly.error_text(caught.value) == "Connection timeout to host http://127.0.0.1:8099"


async def test_plain_http_identity_never_signs_in(session):
    """The HTTPS-off evidence: GET /shelly over plain HTTP without credentials, only an
    HTTP 200 answer with a MAC address counts; a password challenge, a redirect to HTTPS
    or another answer raises and nothing more is sent."""
    async with FakeDevice(password=PASSWORD, routes={"/shelly": GEN2_INFO}) as dev:
        port = int(dev.origin.rsplit(":", 1)[1])
        assert await shelly.plain_http_mac(session, "127.0.0.1", port) == "A8032AB12345"
        assert dev.requests == [("GET", "/shelly", None, None)]
    challenge = web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="x"'})
    moved = web.Response(status=301, headers={"Location": "https://127.0.0.1/shelly"})
    for answer, error in ((challenge, shelly.AuthError), (moved, shelly.HttpsRequiredError),
                          (web.json_response({"id": REALM}), shelly.ShellyError),
                          (web.json_response(GEN2_INFO, status=203), shelly.ShellyError)):
        async with FakeDevice(routes={"/shelly": answer}) as dev:
            port = int(dev.origin.rsplit(":", 1)[1])
            with pytest.raises(error):
                await shelly.plain_http_mac(session, "127.0.0.1", port)
            assert [r[2] for r in dev.requests] == [None]


async def test_answers_with_a_given_pin(session, device_certificate, other_certificate):
    """Try again at a new address: the given pin is used instead of the registry (which has
    none for that origin); another certificate is CertificateChangedError."""
    async with FakeDevice(routes={"/shelly": GEN2_INFO}, ssl=device_certificate.server_context()) as dev:
        assert await shelly.answers(session, dev.origin, device_certificate.sha256) >= 0
        with pytest.raises(shelly.CertificateChangedError):
            await shelly.answers(session, dev.origin, other_certificate.sha256)
        assert device_tls.pin_for(dev.origin) is None


# ---------------------------------------------------------------- Expired nonces and the wait for a restart


class StaleDevice(FakeDevice):
    """A Gen2+ device with a password whose signed requests may be refused although the
    password is right. refuse(number, body) -> challenge parameters or None, asked for every
    signed request with the right password (number counts them from 0): a dict refuses it
    with a new challenge carrying these extra parameters (e.g. {"stale": "true"}, or {} for
    a challenge like any other – the nonce of the process before a restart); None lets it
    pass. refused: the numbers of the refused signed requests."""

    def __init__(self, refuse, **kwargs):
        super().__init__(password=PASSWORD, **kwargs)
        self.refuse, self.signed, self.refused, self.extra = refuse, 0, [], None

    def authorized(self, request, header):
        if not super().authorized(request, header):
            return False
        number, self.signed = self.signed, self.signed + 1
        self.extra = self.refuse(number, self.requests[-1][3])
        if self.extra is None:
            return True
        self.refused.append(number)
        return False

    def ask_password(self):
        answer = super().ask_password()
        if self.extra:
            challenge = answer.headers["WWW-Authenticate"]
            answer.headers["WWW-Authenticate"] = challenge + "".join(f", {k}={v}" for k, v in self.extra.items())
            self.extra = None
        return answer


@pytest.mark.parametrize(("refusals", "stale", "ok", "requests"), [
    (1, "true", True, 3),     # expired nonce: one repeat with the new one
    (1, "TRUE", True, 3),     # the value in any case
    (2, "true", False, 3),    # expired twice: the second is the rejected password
    (1, "false", False, 2),   # stale=false: a rejected password as before
    (1, None, False, 2),      # no stale parameter: a rejected password as before
])
async def test_signed_request_refused_for_an_expired_nonce_is_repeated_once(session, refusals, stale, ok, requests):
    """A 401 with stale=true to the signed request (the password was right, the nonce had
    expired, e.g. the device restarted in between): exactly one repeat, signed for the new
    nonce with SHA-256; a second refusal, or one without stale=true, is the rejected
    password and nothing more is sent."""
    extra = {} if stale is None else {"stale": stale}
    async with StaleDevice(lambda number, _body: extra if number < refusals else None,
                           routes={"/rpc": rpc({"uptime": 5})}) as dev:
        if ok:
            assert await shelly.device_rpc(session, dev.origin, "Sys.GetStatus", None, gen2_auth()) == {"uptime": 5}
        else:
            with pytest.raises(shelly.AuthError, match="rejected the password"):
                await shelly.device_rpc(session, dev.origin, "Sys.GetStatus", None, gen2_auth())
    headers = [h for _m, _p, h, _b in dev.requests]
    assert len(headers) == requests and headers[0] is None and all(h.startswith("Digest ") for h in headers[1:])
    assert all("algorithm=SHA-256" in h for h in headers[1:])
    nonces = [dict((m[0], m[1] or m[2]) for m in DIGEST_RE.findall(h))["nonce"] for h in headers[1:]]
    assert nonces == dev.nonces[: len(nonces)] and len(set(nonces)) == len(nonces)  # each one its own new nonce


async def test_request_sent_only_once_is_never_repeated_for_an_expired_nonce(session):
    """A request that may travel only once (signed from the start for the challenge of the
    request before it): a 401 with stale=true is the rejected password, nothing is repeated."""
    async with StaleDevice(lambda _number, _body: {"stale": "true"}, routes={"/rpc": rpc({})}) as dev:
        presigned = await shelly._challenge(session, dev.origin)
        with pytest.raises(shelly.AuthError, match="rejected the password"):
            await shelly._call(session, dev.origin, "/rpc", gen2_auth(), body={"id": 1, "method": "Sys.GetStatus"},
                               once=True, presigned=presigned)
    assert [h is not None for _m, _p, h, _b in dev.requests] == [False, True]


async def test_websocket_update_refused_for_an_expired_nonce_is_signed_once_more():
    """Shelly.Update over the RPC WebSocket: code 401 to the signed frame whose challenge
    carries stale true is answered with one more frame signed for the new nonce; a second
    such refusal is the rejected password, and so is code 401 without stale."""
    async def run(refusals, stale):
        frames = []

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                frame = json.loads(msg.data)
                frames.append(frame)
                auth = frame.get("auth")
                nonce = str(len(frames))
                challenge = {"auth_type": "digest", "nonce": nonce, "realm": REALM, "algorithm": "SHA-256"}
                signed = sum(1 for f in frames if "auth" in f)
                if auth is None or signed <= refusals:
                    if auth is not None and stale is not None:
                        challenge["stale"] = stale
                    await ws.send_json({"id": frame["id"], "src": REALM, "error": {
                        "code": 401, "message": json.dumps(challenge)}})
                    continue
                ha1 = sha256(f"admin:{REALM}:{PASSWORD}")
                expected = sha256(f"{ha1}:{auth['nonce']}:{auth['nc']}:{auth['cnonce']}:auth:"
                                  f"{sha256('dummy_method:dummy_uri')}")
                assert auth["response"] == expected and auth["nonce"] == str(len(frames) - 1)
                await ws.send_json({"id": frame["id"], "src": REALM, "result": None})
            return ws

        app = web.Application()
        app.router.add_get("/rpc", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            origin = str(server.make_url("")).rstrip("/")
            async with shelly.OtaChannel(origin, gen2_auth()) as channel:
                try:
                    return await channel.update("http://h/x.zip"), frames
                except shelly.AuthError as err:
                    return str(err), frames

    answer, frames = await run(1, True)
    assert answer is True and [f["id"] for f in frames] == [1, 2, 3] and [f["auth"]["algorithm"] for f in frames[1:]] == [
        "SHA-256", "SHA-256"]
    answer, frames = await run(1, "true")
    assert answer is True and len(frames) == 3
    for refusals, stale in ((2, True), (1, None), (1, False)):
        answer, frames = await run(refusals, stale)
        assert "rejected the password" in answer and len(frames) == (3 if stale else 2)


def restarting_device(refuse=(), ready=0, blocked=False, stale=False):
    """Routes and a StaleDevice for native_create (kind "native") or default_config_create
    ("default") over HTTP. The reboot command restarts the device: its uptime counts from
    then (before: 100000 s). Sys.GetStatus after the restart reports the new backup or
    default configuration from its ready-th answer on (counted from 0). refuse: the
    numbers of the signed Sys.GetStatus requests after the restart that are refused with a
    challenge like any other (the nonce of the process before the restart); blocked: those
    get HTTP 429 instead (the sign-in block); stale: the refusals carry stale=true (the
    transport repeats the request once, signed for the new nonce)."""
    loop = asyncio.get_running_loop()
    state = {"since": None, "status": 0, "signed": 0}
    archive = native_zip()

    def after_restart(body):
        return state["since"] is not None and body is not None and body.get("method") == "Sys.GetStatus"

    def counted(_number, body):
        if not after_restart(body):
            return None
        number, state["signed"] = state["signed"], state["signed"] + 1
        if number not in refuse:
            return None
        return {"stale": "true"} if stale else {}

    def answer(_request, body):
        method = body["method"]
        if method == "Shelly.Reboot":
            state["since"] = loop.time()
            result = None
        elif method == "Sys.CreateBackup":
            result = {"key": NATIVE_KEY}
        elif method == "Sys.CreateDefaultConfig":
            result = None
        elif method == "Sys.DownloadBackup":
            result = {"data": base64.b64encode(archive).decode(), "left": 0}
        else:
            assert method == "Sys.GetStatus"
            done = state["since"] is not None and state["status"] >= ready
            if state["since"] is not None:
                state["status"] += 1
            uptime = 100000 if state["since"] is None else loop.time() - state["since"]
            created = 1_800_000_100 if done else 1_800_000_000
            result = {"uptime": uptime, "backup": {"created": created},
                      "default_config": {"exists": done, "created": created if done else None}}
        return {"id": body["id"], "src": REALM, "result": result}

    block = (lambda signed, body: signed and after_restart(body)) if blocked else None
    return StaleDevice(counted, routes={"/rpc": answer}, blocked=block), archive


async def create(session, kind, device):
    """native_create or default_config_create on the device over the real transport."""
    target = shelly_backup.Target(session, 2, device.origin, gen2_auth())
    if kind == "native":
        return await shelly_backup.native_create(target, lambda _step: None)
    return await shelly_backup.default_config_create(target, "Def-Config pass 42", lambda _step: None)


@pytest.mark.parametrize("kind", ["native", "default"])
@pytest.mark.parametrize(("refuse", "ready", "blocked", "stale", "error", "refused"), [
    ((0,), 0, False, False, None, 1),                         # the first one after the restart: not ready yet
    ((0,), 2, False, False, None, 1),                         # once, confirmed two rounds later
    ((0,), 0, False, True, None, 1),                          # expired nonce: repeated by the transport at once
    ((0, 1, 2), 3, False, False, "rejected the password", 2),  # refused twice in a row: the password
    ((1,), 2, False, False, "rejected the password", 1),      # after the restart was seen: the password at once
    ((), 0, True, False, "temporarily blocks sign-ins", 0),    # the sign-in block (429): at once
], ids=["once", "once-then-later", "stale", "twice", "after-restart-seen", "blocked"])
async def test_refused_sign_in_while_waiting_for_the_restart(session, monkeypatch, kind, refuse, ready, blocked, stale,
                                                             error, refused):
    """Device backup and default configuration over the real transport: a signed status
    request refused right after the restart (its nonce came from the process before the
    restart) only means "not ready yet" – the wait goes on and the device confirms it. A
    refusal after the restart was seen (its uptime was read with the password), a second
    refusal in a row or the sign-in block (429) ends the wait with the error; at most two
    refused attempts reach the device."""
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.05)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 2)
    device, archive = restarting_device(refuse, ready, blocked, stale)
    async with device as dev:
        if error is None:
            result = await create(session, kind, dev)
            if kind == "native":
                assert result == (archive, NATIVE_KEY)
            else:
                assert result[0]["exists"] is True and result[0]["created"] == 1_800_000_100
        else:
            with pytest.raises(shelly.AuthError, match=error):
                await create(session, kind, dev)
    assert len(dev.refused) == refused
    statuses = [h for _m, _p, h, b in dev.requests if b and b["method"] == "Sys.GetStatus" and h]
    if blocked:
        assert len(statuses) == 2  # the one before the restart and the blocked one, nothing after it


# ---------------------------------------------------------------- Firmware 2.2.2


def cross_origin(headers):
    """The headers of a request that name an origin (firmware 2.2.2 refuses another one than its own on /rpc)."""
    return [name for name in ("Origin", "Referer") if name in headers]


async def test_no_http_request_names_an_origin():
    """Requests as the app sends them (session of main): no Origin and no Referer reach the
    device – /shelly, an RPC call unsigned and signed, the signed repeat after a stale
    nonce, the challenge request, a GET of the RPC endpoint."""
    async with (
        aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, trust_env=False) as session,
        StaleDevice(lambda number, _body: {"stale": "true"} if number == 0 else None,
                    routes={"/shelly": GEN2_INFO, "/rpc": rpc({}), "*": GEN2_INFO}) as dev,
    ):
        await shelly.answers(session, dev.origin)
        await shelly.device_rpc(session, dev.origin, "Sys.GetStatus", auth=gen2_auth())
        assert await shelly._challenge(session, dev.origin)
        await shelly.device_get(session, dev.origin, "/rpc/Shelly.GetDeviceInfo", gen2_auth())
    assert [(m, p, h is not None) for m, p, h, _b in dev.requests] == [
        ("GET", "/shelly", False), ("POST", "/rpc", False), ("POST", "/rpc", True), ("POST", "/rpc", True),
        ("POST", "/rpc", False), ("GET", "/rpc/Shelly.GetDeviceInfo", False), ("GET", "/rpc/Shelly.GetDeviceInfo", True)]
    assert len(dev.headers) == 7 and all(h["User-Agent"] == USER_AGENT for h in dev.headers)
    assert [cross_origin(h) for h in dev.headers] == [[]] * 7


async def test_websocket_handshake_names_no_origin():
    """The handshake of the update channel, with the headers of the app's session as the
    installation passes them, carries no Origin and no Referer."""
    async def handler(request, _body):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            await ws.send_json({"id": json.loads(msg.data)["id"], "src": REALM, "result": None})
        return ws

    async with (
        aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, trust_env=False) as session,
        FakeDevice(routes={"/rpc": handler}) as dev,
    ):
        async with shelly.OtaChannel(dev.origin, None, session.headers) as channel:
            assert await channel.update("http://h/x.zip") is True
    assert len(dev.headers) == 1 and dev.headers[0]["Upgrade"].lower() == "websocket"
    assert dev.headers[0]["User-Agent"] == USER_AGENT and cross_origin(dev.headers[0]) == []


@pytest.mark.parametrize(("method", "text"), [
    ("Sys.CreateBackup", shelly_backup.NATIVE_UNSUPPORTED),
    ("Sys.CreateDefaultConfig", shelly_backup.DEFAULT_CONFIG_UNSUPPORTED),
    ("Sys.ClearDefaultConfig", shelly_backup.DEFAULT_CONFIG_UNSUPPORTED),
])
@pytest.mark.parametrize("known", [False, True], ids=["no-handler", "unavailable"])
async def test_lost_method_is_named_without_a_restart(session, method, text, known):
    """A protected device whose firmware no longer knows the method ("No handler", code
    404): a text the user understands, no password error, the request signed once and not
    repeated, no restart. Code -114 (unavailable for the moment) stays the device's error."""
    answers = rpc_by_method({"Sys.GetStatus": {"uptime": 5}})

    def answer(request, body):
        if known and body["method"] == method:
            return {"id": body["id"], "src": REALM, "error": {"code": -114, "message": "Resource unavailable"}}
        return answers(request, body)

    async with FakeDevice(password=PASSWORD, routes={"/rpc": answer}) as dev:
        target = shelly_backup.Target(session, 2, dev.origin, gen2_auth())
        with pytest.raises(shelly.ShellyError) as err:
            if method == "Sys.CreateBackup":
                await shelly_backup.native_create(target, lambda _step: None)
            elif method == "Sys.CreateDefaultConfig":
                await shelly_backup.default_config_create(target, "Def-Config pass 42", lambda _step: None)
            else:
                await shelly_backup.default_config_clear(target, "Def-Config pass 42")
    assert str(err.value) == ("Device reports: Resource unavailable (code -114)" if known else text)
    assert not isinstance(err.value, shelly.AuthError)
    assert isinstance(err.value, shelly_backup.MethodGoneError) is not known  # only it notes "not supported"
    asked = [(b["method"], h is not None) for _m, _p, h, b in dev.requests if b["method"] != "Sys.GetStatus"]
    assert asked == [(method, False), (method, True)]


# ---------------------------------------------------------------- Device settings run: the answer to the write is lost


class LostAnswer(FakeDevice):
    """A Shelly holding eco mode (off) whose answer to the settings write gets lost.

    applies: it takes the value first. loss: "drop" closes the connection, "silent" does not
    answer within the time limit, "garbled" answers no JSON. dead: it answers nothing after the write."""

    def __init__(self, gen, loss, applies, dead, password, mac):
        super().__init__(gen=gen, password=password)
        self.loss, self.applies, self.dead = loss, applies, dead
        self.eco, self.writes = False, 0
        info = {**GEN2_INFO, "mac": mac, "auth_en": password is not None}
        if gen == 1:
            info = {"type": "SHSW-1", "mac": mac.upper(), "auth": password is not None, "fw": "20230913-112003/v1.14.0-gcb84623"}
        self.routes = {"/shelly": info, "/rpc": self.rpc, "/settings": self.settings}

    async def write(self, request, value):
        self.writes += 1
        if self.applies:
            self.eco = value
        if self.loss == "garbled":
            return web.Response(text="<html>")
        if self.loss == "silent":
            await asyncio.sleep(1)
        request.transport.close()
        return web.Response()

    async def rpc(self, request, body):
        if body["method"] == "Sys.SetConfig":
            return await self.write(request, body["params"]["config"]["device"]["eco_mode"])
        if self.dead and self.writes:
            request.transport.close()
        result = {"sys": {"device": {"eco_mode": self.eco}}} if body["method"] == "Shelly.GetConfig" else {}
        return web.json_response({"id": body["id"], "result": result})

    async def settings(self, request, _body):
        if "eco_mode_enabled" in request.query:
            return await self.write(request, request.query["eco_mode_enabled"] == "true")
        if self.dead and self.writes:
            request.transport.close()
        return web.json_response({"eco_mode_enabled": self.eco, "sntp": {"server": "time.local"}})


@pytest.fixture
async def settings_run(mgr, session, monkeypatch):
    """settings_run(device, gen) turns eco mode on for device A at that server by a Device
    settings run over the real transport: (result of the device, its entry, finding)."""
    await mgr.scan()
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    monkeypatch.setattr(shelly, "read_settings", REAL_READ_SETTINGS)
    monkeypatch.setattr(shelly, "DEVICE_TIMEOUT", aiohttp.ClientTimeout(total=0.3, sock_connect=0.2))
    mgr.session = session

    async def run_on(device, gen):
        dev = mgr.devices[A]
        dev.update(gen=gen, shelly_id=REALM, eco=False, origin=device.origin, settings_at=READ_AT)
        if device.password:
            mgr.credentials.store(A, mgr.credentials.candidate(gen, REALM, device.password))
        results = await mgr.set_settings("eco", True, [A], confirm=True, user="u")
        return results[0], dev, mgr.events.entries[-1]["findings"][0]

    return run_on


@pytest.mark.parametrize("password", [None, PASSWORD], ids=["open", "password"])
@pytest.mark.parametrize("loss", ["drop", "silent", "garbled"])
@pytest.mark.parametrize("gen", [1, 2])
async def test_lost_answer_to_a_settings_write_is_read_back(mgr, settings_run, gen, loss, password):
    """The device took the value and only its answer is missing: read back, reported as changed
    (no restart named). It did not take it: failed, "nothing changed" is confirmed. The value
    is not sent again by the app."""
    async with LostAnswer(gen, loss, True, False, password, mgr.devices[A]["mac"]) as device:
        result, dev, finding = await settings_run(device, gen)
        assert (result["result"], result["message"], result["restart_required"]) == ("ok", "", False)
        assert dev["eco"] is True and "settings_error" not in dev and finding["detail"] is None
        assert gen == 1 or device.writes == 1
        device.applies, device.eco = False, False
        result, dev, finding = await settings_run(device, gen)
        assert result["result"] == "error" and result["message"].endswith(" – nothing changed")
        assert dev["eco"] is False and finding["result"] == "error" and not mgr.setting_actions


@pytest.mark.parametrize("loss", ["drop", "silent"])
@pytest.mark.parametrize("gen", [1, 2])
async def test_lost_answer_and_no_read_back_is_unverified(mgr, settings_run, gen, loss):
    """Neither the answer to the write nor the read-back arrives: never "nothing changed"; the
    values of the device are marked as not confirmed, the old one stays."""
    async with LostAnswer(gen, loss, True, True, None, mgr.devices[A]["mac"]) as device:
        result, dev, finding = await settings_run(device, gen)
    assert result["result"] == "error" and result["message"] == manager_devices.SETTING_UNVERIFIED
    assert finding["detail"] == manager_devices.SETTING_UNVERIFIED
    assert dev["eco"] is False and dev["settings_error"]


@pytest.mark.parametrize("gen", [1, 2])
async def test_settings_run_on_a_device_never_reached_changed_nothing(mgr, settings_run, gen):
    """No connection to the device at all: failed with "nothing changed", no read-back."""
    async with LostAnswer(gen, "drop", True, False, None, mgr.devices[A]["mac"]) as device:
        pass
    result, dev, _finding = await settings_run(device, gen)
    assert result["result"] == "error" and result["message"].endswith(" – nothing changed")
    assert device.writes == 0 and "settings_error" not in dev


async def test_lost_answer_in_the_dialog_of_one_device_stays_an_error(mgr, settings_run):
    """The dialog of one device raises the error of the write as before (no read-back)."""
    async with LostAnswer(2, "drop", True, False, None, mgr.devices[A]["mac"]) as device:
        mgr.devices[A].update(gen=2, origin=device.origin, eco=False)
        with pytest.raises(aiohttp.ClientError):
            await mgr.change_settings(A, {"eco": True}, "u")
        assert device.requests[-1][3]["method"] == "Sys.SetConfig" and mgr.events.entries[-1]["error"]


@pytest.mark.parametrize(("error", "gen1", "gen2"), [
    (TimeoutError(), True, True),
    (aiohttp.ServerDisconnectedError(), True, True),
    (shelly.UnreadableAnswerError("Invalid response from the device"), True, True),
    (aiohttp.ConnectionTimeoutError("Connection timeout"), True, False),
    (aiohttp.ClientConnectorError(None, OSError(111, "refused")), True, False),
    (shelly.DeviceError("Device reports: x", -103, "x"), False, False),
    (shelly.RejectedError(500), False, False),
    (shelly.AuthError("The Shelly rejected the password"), False, False),
    (shelly.CertificateChangedError("changed"), False, False),
], ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value))
def test_errors_that_leave_a_settings_write_open(error, gen1, gen2):
    """Only a missing or unreadable answer leaves open whether the device took the settings; a
    connection never made does so for Gen1 only (aiohttp may have repeated the GET)."""
    assert (shelly.answer_missing(error, 1), shelly.answer_missing(error, 2)) == (gen1, gen2)
