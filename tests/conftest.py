"""Shared fixtures: a Manager on a temporary /data with all network access mocked.

No test opens a connection: the HA registry, the Shellys and the Shelly cloud are
replaced by in-memory fakes (FakeNet). Tests with local HTTPS servers get self-signed
certificates made with openssl (make_certificate); the device certificate pins
(device_tls) are empty at the start and the end of every test."""

import asyncio
import hashlib
import re
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import aiohttp
import pytest

APP = Path(__file__).resolve().parents[1] / "shelly_firmware_manager" / "app"
sys.path.insert(0, str(APP))

import data_paths
import device_tls
import manager
import manager_backups
import manager_installs
import shelly
import shelly_cloud
import shelly_net
import tls
import web_ui
from aiohttp.test_utils import TestClient, TestServer

OPTIONS = {
    "check_interval_days": 7,
    "check_time": "02:45",
    "download_base_url": "http://192.168.1.2:8098",
    "restrict_downloads_to_devices": True,
    "gen1_updates_enabled": True,
    "max_parallel_installs": 2,
    "log_retention_days": 30,
    "log_entry_limit": 1000,
    "allow_downgrade": True,
    "keep_installed": False,  # switched on by the tests of "Keep installed versions"
    "backup_before_install": False,  # switched on by the tests of the backups
}


# HA device IDs (32 hex characters, as checked by the web UI)
A, B, C = ("0" * 31 + "a", "0" * 31 + "b", "0" * 31 + "c")



def vendor_content(version):
    """Bytes of the fake manufacturer file of a Gen2+ version (1.5.0: b"x" * 70000);
    its offer URL ends in their SHA-256 like the real ones."""
    content = b"x" * 70000
    return content if version == "1.5.0" else version.encode() + content  # another version, another file

class FakeNet:
    """In-memory replacement for registry, devices and manufacturer servers."""

    def __init__(self):
        # device ID -> (registry name, IP, installed version, offered version)
        self.devices = {
            A: ("Kitchen", "192.168.1.10", "1.4.0", "1.5.0"),
            B: ("Hall", "192.168.1.11", "1.5.0", "1.5.0"),
            C: ("Garage", "192.168.1.12", "1.4.0", "1.5.0"),
        }
        self.unreachable = set()
        self.asleep = set()  # devices that do not answer at all (timeout)
        self.battery = set()  # devices whose settings report a sleep period (battery devices)
        self.downloads = 0
        self.offer_calls = 0  # requests with the installed version (next step)
        self.offer_version = "1.5.0"  # stable version offered by the manufacturer's server
        self.steps = {}  # installed version -> next step offered for it (else offer_version)
        self.newest_version = None  # answer without installed version (None: offer_version)
        self.beta_version = None  # beta of the server's answers when asked with beta (None: no beta)
        self.beta_newest_only = False  # the beta only in the answer without installed version
        self.beta_requests = []  # beta flag of every offer request
        self.newest_calls = 0
        self.offer_error = None  # exception raised by requests with the installed version
        self.reference_answer = "1.3.3"  # answer to the reference request (Plus1 1.0.7)
        self.reference_calls = 0
        self.gate = None  # asyncio.Event: device_info waits for it (simulates slow devices)
        self.download_gate = None
        self.info_calls = 0
        self.settings_calls = []  # extended flag of every read_settings call
        self.settings_error = None  # exception raised by read_settings
        self.removed = set()  # devices removed from the HA registry (still answering unless unreachable)
        self.ha_battery = set()  # devices with a Shelly battery sensor in Home Assistant
        self.extra_registry = []  # further registry entries (other integrations, sub-devices)
        self.areas = {}  # area registry of Home Assistant: area ID -> name
        self.device_areas = {}  # device ID -> area ID (registry field area_id)
        self.area_error = None  # exception raised by the request of the area registry
        self.resolvable = set()  # host names that resolve (Host name column)
        self.ha_entries = []  # config entries of the Shelly integration (config_entries/get)
        self.ha_flows = []  # flows in progress (config_entries/flow/progress)
        self.setup_error = None  # exception raised by the request of entries and flows
        self.builds = {}  # offered version -> build ID named by the server
        # HTTPS devices: device ID -> SHA-256 (bytes) of the certificate it presents. Such a
        # device redirects plain HTTP to HTTPS (HttpsRequiredError) and answers at its https
        # origin only with the matching pin (the real shelly.ssl_for decides)
        self.https = {}
        self.certificate_reads = 0  # certificates read (device_tls.read_certificate)
        # HTTPS devices that switched HTTPS off: port 443 refuses the connection, plain HTTP
        # answers without a redirect
        self.https_off = set()
        self.http_mac = {}  # device ID -> MAC address it reports over plain HTTP (default: its own)
        self.http_probes = []  # IPs asked over plain HTTP without credentials (shelly.plain_http_mac)
        # Another Shelly at the address of a device: device ID -> {"mac", "gen"} its device info reports
        self.other_device = {}
        self.auth_lookups = []  # device info requests that looked up the stored credentials (by origin)
        self.asked = []  # origins of every device_info and read_settings call
        # HTTPS certificate set by the app (fixture shelly_certs: Shelly.PutHTTPServerCert/Key, Reboot):
        self.held = {}  # device ID -> {"cert", "key"} (PEM) the device holds; "removed": the removal waits for the reboot
        self.put_calls = []  # (device ID, method, origin) of every upload or removal
        self.put_restart = True  # restart_required of their answers
        self.reboots = []  # device IDs sent Shelly.Reboot
        # What a device does at its reboot (default "new": presents the certificate it holds; "other":
        # another one; "silent": does not answer over HTTPS) and after a removal (default "factory":
        # FACTORY_CERT; "http": HTTPS off, plain HTTP answers; "silent": no answer at all)
        self.boot = {}
        self.presented = {}  # device ID -> CertificateInfo it presents (else the default of certificate())

    def registry(self):
        """Registry entries as delivered by HA."""
        return [
            {"id": i, "name": n, "identifiers": [["shelly", i]], "configuration_url": f"http://{ip}/",
             "connections": [["mac", f"aa:bb:cc:00:00:0{i[-1]}"]], "area_id": self.device_areas.get(i)}
            for i, (n, ip, _v, _o) in self.devices.items()
            if i not in self.removed
        ] + list(self.extra_registry)

    async def area_registry(self):
        """Area registry as delivered by HA."""
        await asyncio.sleep(0)
        if self.area_error is not None:
            raise self.area_error
        return [{"area_id": a, "name": n} for a, n in self.areas.items()]

    def by_origin(self, origin):
        """Device ID for an origin URL (http or https, with or without port), by its IP."""
        device_id = self.at_ip(shelly_net.origin_ip(origin))
        if device_id is None:
            raise RuntimeError(f"no fake device at {origin}")
        return device_id

    def at_ip(self, ip):
        """Device ID with this IP, else None."""
        return next((i for i, d in self.devices.items() if d[1] == ip), None)

    def certificate(self, device_id):
        """CertificateInfo the HTTPS device presents."""
        info = self.presented.get(device_id)
        if info is not None and info.sha256 == self.https[device_id]:
            return info
        return device_tls.CertificateInfo(self.https[device_id], "CN=shelly, O=Allterco", "2025-01-01", "2035-01-01")

    def reach(self, origin):
        """Device ID at an origin as a real request would reach it: an HTTPS device
        refuses plain HTTP (redirect) and needs its pin at the https origin."""
        device_id = self.by_origin(origin)
        if device_id in self.https_off and origin.startswith("https://"):
            shelly.ssl_for(origin)  # like a real request: nothing is opened without a pin
            raise refused(shelly_net.origin_ip(origin))
        if device_id in self.https and device_id not in self.https_off:
            if not origin.startswith("https://"):
                raise shelly.HttpsRequiredError(shelly.HTTPS_REQUIRED)
            pin = shelly.ssl_for(origin)  # CertificateUntrustedError without a pin
            if self.https[device_id] not in pin.digests:
                raise shelly.CertificateChangedError(shelly.CERT_CHANGED, presented=self.https[device_id])
        return device_id


def refused(ip, port=443):
    """The error aiohttp raises when a device refuses the connection (port closed)."""
    key = SimpleNamespace(host=ip, port=port, ssl=True)
    return aiohttp.ClientConnectorError(key, ConnectionRefusedError(111, "Connect call failed"))


def mac_of(device_id):
    """MAC address a fake device reports."""
    return "AABBCC00000" + device_id[-1].upper()


@pytest.fixture
def net(monkeypatch, tmp_path):
    """Patch all files to tmp_path and all network functions to FakeNet."""
    fake = FakeNet()
    monkeypatch.setenv("TZ", "Europe/Berlin")  # what the Supervisor passes (HA time zone)
    data = tmp_path / "data"
    data.mkdir()
    for name, value in {
        "DATA_DIR": data,
        "STATE_FILE": data / "state.json",
        "FW_DIR": data / "firmware",
        "CREDENTIALS_FILE": data / "credentials.json",
        "BACKUP_KEYS_FILE": data / "backup_keys.json",
        "DEFAULT_CONFIG_PASSWORDS_FILE": data / "default_config_passwords.json",
        "CHANGELOG_FILE": data / "changelog.json",
        "EVENTS_FILE": data / "events.json",
        "BACKUP_DIR": data / "backups",
        "SETTINGS_FILE": data / "settings.json",
    }.items():
        monkeypatch.setattr(data_paths, name, value)

    async def resolve(url):
        return url.rstrip("/")

    async def device_info(_session, origin, auth_for=None, on_identity=None):
        if fake.gate is not None:
            await fake.gate.wait()
        fake.asked.append(origin)
        device_id = fake.reach(origin)
        if device_id in fake.unreachable:
            raise shelly.ShellyError("Device not reachable")
        if device_id in fake.asleep:
            raise TimeoutError()
        other = fake.other_device.get(device_id, {})
        mac, gen = other.get("mac", mac_of(device_id)), other.get("gen", 2)
        if on_identity:
            on_identity(gen, f"shelly-{device_id}", mac)
        if auth_for is not None:  # like the real one: credentials are looked up after /shelly
            auth_for(gen)
            fake.auth_lookups.append(origin)
        fake.info_calls += 1
        return {
            "auth_enabled": False,
            "gen": gen,
            "shelly_id": f"shelly-{device_id}",
            "type": "Plus1",
            "model": "SNSW-001X16EU",
            "mac": mac,
            "version": fake.devices[device_id][2],
            "build": "build-" + fake.devices[device_id][2],
        }

    async def read_settings(*args, **_kwargs):
        fake.settings_calls.append(args[5] if len(args) > 5 else False)  # extended flag
        fake.asked.append(args[2])
        if fake.settings_error is not None:
            raise fake.settings_error
        answer = {"shelly_name": "plus1", "ntp": "time.local", "eco": False, "ap": False, "ble": "unsupported", "outputs": []}
        # The device reports its sleep period (battery device) whenever it answers
        device_id = fake.at_ip(shelly_net.origin_ip(args[2]))
        if device_id in fake.https or device_id in fake.https_off:
            fake.reach(args[2])
        answer["battery"] = device_id in fake.battery
        return answer

    def offer(version):
        # Like the real Gen2+ URLs the offer URL ends in the SHA-256 of the file
        sha = hashlib.sha256(vendor_content(version)).hexdigest()
        return {"version": version, "url": f"https://fw.example/Plus1-{version}/{sha}", "steps": "1",
                "build": fake.builds.get(version, "")}

    def with_beta(answer, beta):
        # Option beta_firmware: the beta of the server's answer (fake.beta_version)
        if answer is not None and beta and fake.beta_version:
            beta_offer = offer(fake.beta_version)
            answer.update(beta_version=fake.beta_version, beta_url=beta_offer["url"], beta_build=beta_offer["build"])
        return answer

    async def fetch_offer(_session, fw_type, _pins=None, version=None, beta=False):
        fake.beta_requests.append(beta)
        if (fw_type, version) == ("Plus1", "1.0.7"):  # reference request of every check
            fake.reference_calls += 1
            return offer(fake.reference_answer) if fake.reference_answer else None
        if version is None:  # newest version
            fake.newest_calls += 1
            return with_beta(offer(fake.newest_version or fake.offer_version), beta)
        fake.offer_calls += 1
        if fake.offer_error is not None:
            raise fake.offer_error
        return with_beta(offer(fake.steps.get(version, fake.offer_version)), beta and not fake.beta_newest_only)

    async def download_firmware(_session, url, target_dir, _pins=None, https_only=False):
        fake.downloads += 1
        if fake.download_gate is not None:
            await fake.download_gate.wait()
        version = url.rsplit("/", 2)[-2].split("-", 1)[-1]
        content = vendor_content(version)
        sha = hashlib.sha256(content).hexdigest()
        (target_dir / f"{sha}.zip").write_bytes(content)
        return f"{sha}.zip", sha, len(content), True

    async def refresh(*_args, **_kwargs):
        return None

    async def host_resolves(host):
        return host in fake.resolvable

    async def read_certificate(ip, port=443):
        device_id = fake.at_ip(ip)
        if device_id in fake.https_off:
            raise ConnectionRefusedError(111, "Connect call failed")
        if device_id not in fake.https or port != 443:
            raise OSError("no TLS server")
        fake.certificate_reads += 1
        return fake.certificate(device_id)

    async def plain_http_mac(_session, ip):
        fake.http_probes.append(ip)
        device_id = fake.at_ip(ip)
        if device_id is None or device_id in fake.unreachable:
            raise OSError("no answer")
        if device_id in fake.asleep:
            raise TimeoutError()
        if device_id in fake.https and device_id not in fake.https_off:
            raise shelly.HttpsRequiredError(shelly.HTTPS_REQUIRED)
        return fake.http_mac.get(device_id, mac_of(device_id))

    class NoWebSocket:
        """Gen2+ installations try the device WebSocket first; in tests there is
        none unless a test installs its own fake (the HTTP fallback is used)."""

        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            raise OSError("no device WebSocket in tests")

    monkeypatch.setattr(shelly_net, "resolve_device_origin", resolve)
    monkeypatch.setattr(shelly, "device_info", device_info)
    monkeypatch.setattr(shelly, "read_settings", read_settings)
    monkeypatch.setattr(shelly_cloud, "fetch_offer", fetch_offer)
    monkeypatch.setattr(shelly_cloud, "download_firmware", download_firmware)
    monkeypatch.setattr(shelly, "OtaChannel", NoWebSocket)
    monkeypatch.setattr(shelly_net, "host_resolves", host_resolves)
    monkeypatch.setattr(device_tls, "read_certificate", read_certificate)
    monkeypatch.setattr(shelly, "plain_http_mac", plain_http_mac)
    monkeypatch.setattr(manager_backups, "AFTER_UPDATE_WAIT_S", 0)
    fake.refresh = refresh
    fake.data = data
    return fake


class Certificate(NamedTuple):
    """A self-signed test certificate: PEM file, key file, SHA-256 fingerprint 'AB:CD:…'
    and the DER form."""

    cert: Path
    key: Path
    fingerprint: str
    der: bytes

    @property
    def sha256(self):
        """SHA-256 of the DER form (the value a device pin stores)."""
        return hashlib.sha256(self.der).digest()

    def server_context(self):
        """TLS context of a local test server that presents this certificate."""
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(self.cert, self.key)
        return context


FACTORY_CERT = bytes(range(100, 132))  # SHA-256 of the factory certificate a Shelly presents after a removal
OTHER_CERT = bytes(range(200, 232))  # SHA-256 of a certificate other than the one the app sent


@pytest.fixture
def shelly_certs(net, monkeypatch):
    """The HTTPS certificate of the FakeNet Shellys: shelly.put_server_certificate,
    put_server_key, remove_server_certificate and restart reach the device like any request
    (net.reach: an https origin only with its pin) and are recorded; a device holds what it
    was sent and presents it after Shelly.Reboot (net.boot decides otherwise). Short waits
    after the restart (settle 0, polls of 10 ms, seen down after 0.1 s, limit 0.3 s)."""

    async def put(_session, origin, cert_pem, _auth=None):
        device_id = net.reach(origin)
        net.put_calls.append((device_id, "Shelly.PutHTTPServerCert", origin))
        net.held[device_id] = {"cert": cert_pem, "key": None}

    async def put_key(_session, origin, key_pem, _auth=None):
        device_id = net.reach(origin)
        net.put_calls.append((device_id, "Shelly.PutHTTPServerKey", origin))
        net.held[device_id]["key"] = key_pem
        return net.put_restart

    async def remove(_session, origin, _auth=None):
        device_id = net.reach(origin)
        net.put_calls.append((device_id, "Shelly.PutHTTPServerCert", origin))
        net.held[device_id] = "removed"
        return net.put_restart

    async def restart(_session, _gen, origin, _auth=None):
        device_id = net.reach(origin)
        net.reboots.append(device_id)
        held, boot = net.held.get(device_id), net.boot.get(device_id)
        if held == "removed":
            if (boot or "factory") == "factory":
                net.https[device_id] = FACTORY_CERT
            elif boot == "http":
                net.https_off.add(device_id)
            else:
                net.https.pop(device_id, None)
        elif isinstance(held, dict) and boot != "silent":
            der = ssl.PEM_cert_to_DER_cert(held["cert"])
            net.presented[device_id] = device_tls.certificate_info(der)
            net.https[device_id] = OTHER_CERT if boot == "other" else hashlib.sha256(der).digest()

    monkeypatch.setattr(shelly, "put_server_certificate", put)
    monkeypatch.setattr(shelly, "put_server_key", put_key)
    monkeypatch.setattr(shelly, "remove_server_certificate", remove)
    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(manager_installs, "RESTART_SETTLE_S", 0)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "RESTART_DOWN_S", 0.1)
    monkeypatch.setattr(manager_installs, "RESTART_WAIT_S", 0.3)
    return net


@pytest.fixture(scope="session")
def make_certificate(tmp_path_factory):
    """make_certificate(name) -> Certificate: a fresh self-signed EC certificate with
    subject CN=<name>, O=Test devices (two days valid; the same name gives the same
    certificate within the session, another name another certificate). Skips without
    openssl."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl is needed to make the test certificate")
    made = {}

    def make(name):
        if name not in made:
            folder = tmp_path_factory.mktemp("tls")
            cert, key = folder / "cert.pem", folder / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", f"/CN={name}/O=Test devices"],
                check=True, capture_output=True,
            )
            der = ssl.PEM_cert_to_DER_cert(cert.read_text())
            made[name] = Certificate(cert, key, tls.format_fingerprint(hashlib.sha256(der).digest()), der)
        return made[name]

    return make


@pytest.fixture(scope="session")
def certificate(make_certificate):
    """The certificate of a pinned Shelly server (CN=updates.shelly.cloud)."""
    return make_certificate("updates.shelly.cloud")


@pytest.fixture(autouse=True)
def no_device_pins():
    """No device certificate pin is set before a test and none is left after it."""
    device_tls.set_pins({})
    yield
    device_tls.set_pins({})


# Running time and Wi-Fi signal during an installation: not reported by default (tests of
# the weak-Wi-Fi tolerance set their own answer; the real function is kept for its own tests)
REAL_LINK_STATUS = shelly.link_status


@pytest.fixture(autouse=True)
def no_link_status(monkeypatch):
    """shelly.link_status answers {"uptime": None, "rssi": None} unless a test replaces it."""

    async def unknown(*_args, **_kwargs):
        return {"uptime": None, "rssi": None}

    monkeypatch.setattr(shelly, "link_status", unknown)


# Update steps the device reports (two-step update): none by default, so a device that comes
# back on its old version never makes a real request (the real function is kept for its own tests)
REAL_UPDATE_NSTEPS = shelly.update_nsteps


@pytest.fixture(autouse=True)
def no_update_nsteps(monkeypatch):
    """shelly.update_nsteps answers None unless a test replaces it."""

    async def unknown(*_args, **_kwargs):
        return None

    monkeypatch.setattr(shelly, "update_nsteps", unknown)


@pytest.fixture
def quick_install(monkeypatch):
    """Short installation timings for installs that run to the end in a test
    (first poll at once, then every 10 ms, limits of 0.1 s and 0.3 s, also for the second
    pass of a two-step update, which polls every 10 ms as well)."""
    monkeypatch.setattr(manager_installs, "INSTALL_FIRST_CHECK_S", 0)
    monkeypatch.setattr(manager_installs, "INSTALL_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "INSTALL_NO_DOWNLOAD_S", 0.1)
    monkeypatch.setattr(manager_installs, "INSTALL_WAIT_S", 0.3)
    monkeypatch.setattr(manager_installs, "TWO_STEP_START_S", 0.3)  # second pass of a two-step update
    monkeypatch.setattr(manager_installs, "TWO_STEP_FINISH_S", 0.3)
    monkeypatch.setattr(manager_installs, "OTA_POLL_S", 0.01)
    monkeypatch.setattr(manager_installs, "OTA_BOOT_WAIT_S", 0.3)


@pytest.fixture
def updating(mgr, net, monkeypatch, quick_install):
    """End-to-end installs against FakeNet: the update command "installs" the version
    of the served store file on the fake device; short timings. The returned dict's
    "accept" = False makes the device ignore the command."""
    result = {"accept": True}

    async def trigger(_session, _gen, origin, url, _auth=None):
        if result["accept"]:
            device = net.by_origin(origin)
            version = mgr.firmware[url.rsplit("/", 1)[-1]]["version"]
            net.devices[device] = (*net.devices[device][:2], version, version)

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    return result


@pytest.fixture
async def mgr(net):
    """Manager with fake registry; notifications are recorded instead of sent."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    m.first_start_open = False  # tests start like an installation that already answered the question

    async def registry():
        await asyncio.sleep(0)
        return net.registry()

    async def notify(*args):
        m.notified.append(args)
        return True

    async def battery_devices():
        await asyncio.sleep(0)
        return set(net.ha_battery)

    async def setup_state():
        await asyncio.sleep(0)
        if net.setup_error is not None:
            raise net.setup_error
        return list(net.ha_entries), list(net.ha_flows)

    m.notified = []
    m._registry = registry
    m._ha_setup_state = setup_state
    m._battery_devices = battery_devices
    m._area_registry = net.area_registry
    m.notify = notify
    m.changelogs.refresh = net.refresh
    return m


@pytest.fixture
async def client(mgr):
    """Test client of the UI app with the CSRF token of the delivered page; the test
    server connects from 127.0.0.1, which plays the Ingress proxy here."""
    app = web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1")
    async with TestClient(TestServer(app)) as c:
        page = await (await c.get("/")).text()
        c.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
        yield c
