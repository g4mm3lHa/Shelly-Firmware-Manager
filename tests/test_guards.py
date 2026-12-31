"""Unit tests of the protective checks: device addresses (private networks only),
device authentication (no downgrade), certificate pinning, manufacturer URLs, version
comparison, strict patterns and the size check of ZIP archives.

Pure functions – no network; name resolution is replaced where it is needed."""

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import socket
import struct
import zipfile
from pathlib import Path

import aiohttp
import app_options
import manager
import manager_core
import pytest
import shelly
import shelly_cloud
import shelly_net
import store_transfer
import tls
from conftest import OPTIONS
from shelly import DeviceAuth, ShellyError
from store_transfer import TransferError

# ---------------------------------------------------------------- Device addresses


@pytest.mark.parametrize(
    "address",
    ["10.0.0.1", "10.255.255.254", "172.16.0.1", "172.31.255.254", "192.168.0.1", "192.168.178.50", "fc00::1", "fd12:3456::1"],
)
def test_lan_addresses_accepted(address):
    """The private IPv4 ranges and the unique local IPv6 addresses are accepted."""
    assert shelly_net.is_lan_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "::1",  # loopback
        "0.0.0.0", "::",  # unspecified
        "169.254.169.254", "fe80::1",  # link-local
        "100.64.0.1",  # carrier-grade NAT
        "172.15.255.255", "172.32.0.1", "192.169.0.1", "11.0.0.1",  # just outside the private ranges
        "8.8.8.8", "2001:4860:4860::8888",  # public
        "224.0.0.1", "ff02::1", "255.255.255.255",  # multicast, broadcast
        "198.18.0.1", "192.0.2.1", "192.0.0.8", "240.0.0.1",  # benchmark, documentation, reserved
        "::ffff:192.168.1.5", "::ffff:127.0.0.1",  # IPv4 written as IPv6
        "2002:c0a8:101::", "2001::1", "64:ff9b::c0a8:101",  # 6to4, Teredo, NAT64
    ],
)
def test_other_addresses_refused(address):
    """Everything outside the fixed list is refused – whatever the Python version in
    use counts as "private"."""
    assert not shelly_net.is_lan_address(ipaddress.ip_address(address))


async def test_device_origin_from_a_private_address():
    """An http URL with a private address becomes the origin; the port is kept. An https
    URL on port 443 (written or implied) becomes 'https://<ip>:443', IPv6 in brackets."""
    assert await shelly_net.resolve_device_origin("http://192.168.1.10/") == "http://192.168.1.10:80"
    assert await shelly_net.resolve_device_origin("http://10.0.0.7:8080/path") == "http://10.0.0.7:8080"
    assert await shelly_net.resolve_device_origin("http://[fd00::7]/") == "http://[fd00::7]:80"
    assert await shelly_net.resolve_device_origin("https://192.168.1.10/") == "https://192.168.1.10:443"
    assert await shelly_net.resolve_device_origin("https://192.168.1.10:443/path") == "https://192.168.1.10:443"
    assert await shelly_net.resolve_device_origin("HTTPS://[fd00::7]/") == "https://[fd00::7]:443"
    assert await shelly_net.resolve_device_origin("https://[fd00::7]:443") == "https://[fd00::7]:443"


@pytest.mark.parametrize(
    "url",
    [
        None, "", "192.168.1.10",  # no URL
        "https://192.168.1.10:8443/", "https://192.168.1.10:80/",  # https only on port 443
        "ftp://192.168.1.10/", "ws://192.168.1.10/", "wss://192.168.1.10/",  # other schemes
        "http://admin:secret@192.168.1.10/", "http://admin@192.168.1.10/",  # no credentials in the address
        "https://admin:secret@192.168.1.10/", "https://admin@192.168.1.10:443/",
        "https://8.8.8.8/", "https://127.0.0.1/", "https://[::1]/", "https://[fe80::1]/",  # https: LAN only
        "http://127.0.0.1/", "http://169.254.169.254/", "http://8.8.8.8/", "http://[::1]/", "http://100.64.0.1/",
        "http://[::ffff:192.168.1.10]/",
    ],
)
async def test_device_origin_refused(url):
    """No usable or no private address: the device is never contacted."""
    with pytest.raises(ShellyError):
        await shelly_net.resolve_device_origin(url)


async def test_device_origin_needs_every_resolved_address_private(monkeypatch):
    """A host name that also resolves to a public address is refused as a whole."""
    answers = {"good.lan": ["192.168.1.20", "10.0.0.20"], "mixed.lan": ["192.168.1.20", "203.0.113.5"],
               "v6.lan": ["fd00::20"]}
    ports = []

    async def getaddrinfo(host, port, **_kwargs):
        ports.append(port)
        return [(None, None, None, "", (address, port)) for address in answers[host]]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    assert await shelly_net.resolve_device_origin("http://good.lan/") == "http://10.0.0.20:80"
    with pytest.raises(ShellyError, match=r"203\.0\.113\.5 is not in a private network"):
        await shelly_net.resolve_device_origin("http://mixed.lan/")
    # https: the same pinning of the lowest LAN address, port 443
    assert await shelly_net.resolve_device_origin("https://good.lan/") == "https://10.0.0.20:443"
    assert await shelly_net.resolve_device_origin("https://v6.lan/") == "https://[fd00::20]:443"
    with pytest.raises(shelly_net.AddressError) as err:
        await shelly_net.resolve_device_origin("https://mixed.lan/")
    assert err.value.reason == shelly_net.ADDRESS_NOT_PRIVATE
    assert ports == [80, 80, 443, 443, 443]


async def test_lan_address_of_a_host(monkeypatch):
    """resolve_lan_address: a LAN IP stays; a host name counts only if every address it
    resolves to is a LAN address; public, loopback and unresolved hosts give None."""
    answers = {"ha.lan": ["192.168.1.2", "fd00::2"], "mixed.lan": ["192.168.1.2", "203.0.113.5"], "out.example": ["203.0.113.5"]}

    async def getaddrinfo(host, port, **_kwargs):
        if host not in answers:
            raise socket.gaierror("unknown")
        return [(None, None, None, "", (address, port)) for address in answers[host]]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    assert await shelly_net.resolve_lan_address("192.168.1.2") == "192.168.1.2"
    assert await shelly_net.resolve_lan_address("fd12::5") == "fd12::5"
    assert await shelly_net.resolve_lan_address("ha.lan") == "192.168.1.2"
    for host in ("203.0.113.5", "127.0.0.1", "mixed.lan", "out.example", "missing.lan"):
        assert await shelly_net.resolve_lan_address(host) is None


# Kernel lists of a container in the internal network of Home Assistant that also has an
# address in the home network: (IPv4 routing table, IPv6 interface addresses)
FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     +-- 172.30.32.0/23 2 0 2
        |-- 172.30.32.0
           /23 link UNICAST
        |-- 172.30.33.7
           /32 host LOCAL
        |-- 172.30.33.255
           /32 link BROADCAST
     +-- 192.168.1.0/24 2 0 2
        |-- 192.168.1.40
           /32 host LOCAL
"""
IF_INET6 = """00000000000000000000000000000001 01 80 10 80       lo
fd0cac1e210000000000000000000007 02 40 00 80     eth0
fe80000000000000004209fffe1e2007 02 40 20 80     eth0
"""


def test_own_addresses_from_the_kernel_lists(tmp_path, monkeypatch):
    """Device addresses: the app's own addresses are the '/32 host LOCAL' entries of the IPv4
    routing table and the IPv6 interface addresses (no network, broadcast or route entry);
    a list that cannot be read adds nothing."""
    fib, inet6 = tmp_path / "fib_trie", tmp_path / "if_inet6"
    fib.write_text(FIB_TRIE)
    inet6.write_text(IF_INET6)
    monkeypatch.setattr(shelly_net, "FIB_TRIE", fib)
    monkeypatch.setattr(shelly_net, "IF_INET6", inet6)
    assert shelly_net.own_addresses() == {ipaddress.ip_address(a) for a in (
        "127.0.0.1", "172.30.33.7", "192.168.1.40", "::1", "fd0c:ac1e:2100::7", "fe80::42:9ff:fe1e:2007")}
    monkeypatch.setattr(shelly_net, "FIB_TRIE", tmp_path / "missing")
    assert shelly_net.own_addresses() == {ipaddress.ip_address(a) for a in ("::1", "fd0c:ac1e:2100::7", "fe80::42:9ff:fe1e:2007")}
    monkeypatch.setattr(shelly_net, "IF_INET6", tmp_path / "missing")
    assert shelly_net.own_addresses() == set()


OWN = ("192.168.1.40", "fd5e:1::7")  # own addresses of the app outside the internal networks of Home Assistant
# Addresses in the IPv6 network of the Supervisor's internal network (with IPv6 switched on)
HA_IPV6 = ("fd0c:ac1e:2100::2", "fd0c:ac1e:2100:ffff::1")


@pytest.mark.parametrize("address", ["172.30.32.1", "172.30.32.2", "172.30.33.254", *HA_IPV6, *OWN])
async def test_home_assistant_addresses_refused_as_device_address(monkeypatch, address):
    """Device addresses: the internal network of Home Assistant (172.30.32.0/23 and its IPv6
    network fd0c:ac1e:2100::/48) and the app's own addresses are refused with reason home_assistant and their own text – also behind a
    host name and over https; the address stays a LAN address (rule of the download base
    URL, unchanged), and a stored origin there is not kept."""
    monkeypatch.setattr(shelly_net, "own_addresses", lambda: {ipaddress.ip_address(a) for a in OWN})
    ip = ipaddress.ip_address(address)
    host = f"[{address}]" if ip.version == 6 else address
    assert shelly_net.is_lan_address(ip) and not shelly_net.is_device_address(ip)
    for url in (f"http://{host}/", f"https://{host}/"):
        with pytest.raises(shelly_net.AddressError) as err:
            await shelly_net.resolve_device_origin(url)
        assert err.value.reason == shelly_net.ADDRESS_HOME_ASSISTANT
        assert str(err.value) == shelly_net.home_assistant_text(address)
        assert "Home Assistant itself" in str(err.value) and "Shelly integration" in str(err.value)
    assert not shelly_net.lan_origin(f"http://{host}:80")

    async def getaddrinfo(name, port, **_kwargs):
        return [(None, None, None, "", (a, port)) for a in ("192.168.1.20", address)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    with pytest.raises(shelly_net.AddressError) as err:
        await shelly_net.resolve_device_origin("http://mixed.lan/")  # one address of HA refuses the name
    assert err.value.reason == shelly_net.ADDRESS_HOME_ASSISTANT


@pytest.mark.parametrize("address", ["172.30.31.255", "172.30.34.1", "172.16.0.1", "192.168.1.10", "10.0.0.7", "fd00::7",
                                     "fd0c:ac1e:20ff:ffff::1", "fd0c:ac1e:2101::1"])
async def test_lan_addresses_next_to_home_assistant_stay_device_addresses(monkeypatch, address):
    """Device addresses: the usual private addresses, also right next to 172.30.32.0/23 and
    fd0c:ac1e:2100::/48, are still pinned as before."""
    monkeypatch.setattr(shelly_net, "own_addresses", lambda: {ipaddress.ip_address(a) for a in OWN})
    ip = ipaddress.ip_address(address)
    host = f"[{address}]" if ip.version == 6 else address
    assert shelly_net.is_device_address(ip)
    assert await shelly_net.resolve_device_origin(f"http://{host}/") == f"http://{host}:80"
    assert shelly_net.lan_origin(f"https://{host}:443")


async def test_download_base_url_keeps_its_rule_for_home_assistant_addresses(monkeypatch):
    """The refusal of addresses of Home Assistant applies to devices only: the download base
    URL and the host port check (resolve_lan_address) accept them as before."""
    monkeypatch.setattr(shelly_net, "own_addresses", lambda: {ipaddress.ip_address(a) for a in OWN})
    assert app_options.download_base_problem("http://172.30.32.1:8098") is None
    assert app_options.download_base_problem("http://192.168.1.40:8098") is None
    assert await shelly_net.resolve_lan_address("172.30.32.1") == "172.30.32.1"


# ---------------------------------------------------------------- Device authentication


def test_gen1_answers_basic_only():
    """Gen1: Basic Auth with the user "admin" or the user name of the credentials; another
    scheme is refused."""
    auth = DeviceAuth(gen=1, password="pw")
    token = base64.b64encode(b"admin:pw").decode()
    assert auth.authorization('Basic realm="shelly"', "GET", "/settings") == f"Basic {token}"
    with pytest.raises(ShellyError):
        auth.authorization('Digest realm="x", nonce="1"', "GET", "/settings")
    named = DeviceAuth(gen=1, password="pw", user="ops")
    assert named.authorization('Basic realm="shelly"', "GET", "/settings") == "Basic " + base64.b64encode(
        b"ops:pw").decode()


def test_gen2_digest_ignores_the_gen1_user_name():
    """Gen2+ always signs as "admin", also when credentials carry another user name."""
    auth = DeviceAuth(gen=2, password="pw", user="ops")
    header = auth.authorization('Digest qop="auth", realm="r", nonce="1", algorithm=SHA-256', "GET", "/rpc")
    assert 'username="admin"' in header


def test_gen2_digest_response_is_sha256():
    """Gen2+: Digest with SHA-256, computed from the stored HA1 of this device."""
    realm, nonce = "shellyplus1-aabbcc", "1700000000"
    auth = DeviceAuth(gen=2, ha1=shelly.gen2_ha1(realm, "pw"), realm=realm)
    header = auth.authorization(f'Digest qop="auth", realm="{realm}", nonce="{nonce}", algorithm=SHA-256', "POST", "/rpc")
    fields = dict(part.strip().split("=", 1) for part in header.removeprefix("Digest ").split(","))
    cnonce = fields["cnonce"].strip('"')
    ha1 = hashlib.sha256(f"admin:{realm}:pw".encode()).hexdigest()
    ha2 = hashlib.sha256(b"POST:/rpc").hexdigest()
    expected = hashlib.sha256(f"{ha1}:{nonce}:00000001:{cnonce}:auth:{ha2}".encode()).hexdigest()
    assert fields["response"].strip('"') == expected and fields["algorithm"] == "SHA-256"
    assert fields["username"] == '"admin"' and fields["realm"] == f'"{realm}"'


@pytest.mark.parametrize(
    "challenge",
    [
        'Basic realm="shellyplus1-aabbcc"',  # would send the password almost in plain text
        'Digest realm="shellyplus1-aabbcc", nonce="1", algorithm=MD5',  # weaker hash
        'Digest realm="shellyplus1-aabbcc", algorithm=SHA-256',  # no nonce
        'Digest nonce="1", algorithm=SHA-256',  # no realm
        'Digest realm="shellyplus1-aabbcc", nonce="1", algorithm=SHA-256, qop="auth-int"',
        'Digest realm="another-device", nonce="1", algorithm=SHA-256',  # HA1 is bound to the device ID
    ],
)
def test_gen2_never_downgrades(challenge):
    """Gen2+: no Basic Auth, no other hash, and a stored HA1 only for its own device."""
    auth = DeviceAuth(gen=2, ha1=shelly.gen2_ha1("shellyplus1-aabbcc", "pw"), realm="shellyplus1-aabbcc")
    with pytest.raises(ShellyError):
        auth.authorization(challenge, "GET", "/rpc/Shelly.GetConfig")


def test_device_auth_hides_its_secrets():
    """Neither password nor HA1 can end up in a log line through repr()."""
    assert "pw" not in repr(DeviceAuth(gen=1, password="pw"))
    assert "abc123" not in repr(DeviceAuth(gen=2, ha1="abc123", realm="r"))


# ---------------------------------------------------------------- Certificate pinning

FINGERPRINT = hashlib.sha256(b"certificate").digest()


def test_fingerprint_notations():
    """Colons, spaces or plain hex, upper or lower case; anything else is refused."""
    plain = FINGERPRINT.hex()
    for text in (plain, plain.upper(), tls.format_fingerprint(FINGERPRINT), " ".join(plain[i : i + 2] for i in range(0, 64, 2))):
        assert tls.parse_fingerprint(text) == FINGERPRINT
    for text in ("", None, plain[:-2], plain + "00", "zz" * 32):
        with pytest.raises(ValueError):
            tls.parse_fingerprint(text)


@pytest.mark.parametrize("host", ["shelly.cloud", "updates.shelly.cloud", "a.b.shelly.cloud", "UPDATES.Shelly.Cloud"])
def test_pin_hosts_accepted(host):
    """Hosts below shelly.cloud may be pinned."""
    assert tls.is_shelly_host(host)


@pytest.mark.parametrize(
    "host", ["", None, "example.com", "shelly.cloud.example.com", "notshelly.cloud", "shelly.cloud\n", "updates.shelly.cloud/x"]
)
def test_pin_hosts_refused(host):
    """No other host – also no look-alike and no trailing line break."""
    assert not tls.is_shelly_host(host)


def test_pins_apply_to_their_host_only():
    """A pinned host is checked against its fingerprints; every other host keeps the
    normal certificate validation. A pin for a foreign host is a configuration error."""
    pins = tls.CertificatePins([{"host": "Updates.Shelly.Cloud", "sha256": tls.format_fingerprint(FINGERPRINT)}])
    pinned = pins.ssl_for("https://updates.shelly.cloud/update/Plus1")
    assert isinstance(pinned, tls.FingerprintSet) and pinned.digests == {FINGERPRINT}
    assert pins.ssl_for("https://fwcdn.shelly.cloud/x") is True
    with pytest.raises(ValueError):
        tls.CertificatePins([{"host": "example.com", "sha256": FINGERPRINT.hex()}])


class FakeTransport:
    """Transport of a TLS connection that presented the given certificate."""

    def __init__(self, certificate):
        self.certificate = certificate

    def get_extra_info(self, name):
        """What aiohttp asks for after the handshake."""
        if name == "sslcontext":
            return True
        if name == "ssl_object":
            return self
        return ("203.0.113.1", 443)

    def getpeercert(self, binary_form=False):
        """The certificate as sent by the server."""
        return self.certificate


def test_fingerprint_set_accepts_only_its_certificates():
    """One of several pinned certificates is accepted, any other is refused."""
    pins = tls.FingerprintSet([FINGERPRINT, hashlib.sha256(b"second").digest()])
    pins.check(FakeTransport(b"certificate"))
    pins.check(FakeTransport(b"second"))
    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        pins.check(FakeTransport(b"another certificate"))


# ---------------------------------------------------------------- Manufacturer URLs and versions


@pytest.mark.parametrize(
    "url", ["https://updates.shelly.cloud/update/Plus1", "https://fwcdn.shelly.cloud/a/b", "http://archive.shelly.cloud/x"]
)
def test_download_sources_accepted(url):
    """Only servers below shelly.cloud."""
    shelly_cloud.check_download_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/fw.zip", "https://shelly.cloud.example.com/fw.zip", "https://notshelly.cloud/fw.zip",
        "https://user@updates.shelly.cloud/fw.zip", "ftp://updates.shelly.cloud/fw.zip", "file:///data/firmware/x",
        "https://192.168.1.2/fw.zip",
        "https://:secret@updates.shelly.cloud/fw.zip", "https://@updates.shelly.cloud/fw.zip",
        "https://updates.shelly.cloud:8443/fw.zip", "https://updates.shelly.cloud:80/fw.zip",
        "http://updates.shelly.cloud:443/fw.zip", "https://updates.shelly.cloud:/fw.zip",
        "https://updates.shelly.cloud:0/fw.zip", "https://updates.shelly.cloud:99999/fw.zip",
        "https://updates.shelly.cloud:x/fw.zip", "https://under_score.shelly.cloud/fw.zip",
        "https://updates.shelly.cloud./fw.zip",
    ],
)
def test_download_sources_refused(url):
    """No other host (the host rule of the certificate pins, tls.is_shelly_host), no user name
    or password (also an empty one), no port but the default one of the scheme, no other scheme;
    the refusal never names a password."""
    with pytest.raises(ShellyError) as refused:
        shelly_cloud.check_download_url(url)
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize("url", ["https://fwcdn.shelly.cloud:443/x", "http://archive.shelly.cloud:80/x"])
def test_default_ports_of_download_sources_accepted(url):
    """The default port of the scheme may be named."""
    shelly_cloud.check_download_url(url)


def test_gen2_downloads_are_https_only():
    """https_only (Gen2+ firmware) refuses plain http even from the manufacturer."""
    shelly_cloud.check_download_url("https://fwcdn.shelly.cloud/x", https_only=True)
    with pytest.raises(ShellyError):
        shelly_cloud.check_download_url("http://fwcdn.shelly.cloud/x", https_only=True)


def test_version_order():
    """Gen1 and Gen2+ notations compare by number; a final version ranks above its
    pre-releases; a text without a version is an error."""
    parse = shelly.parse_version
    assert parse("1.4.4") < parse("1.5.0") < parse("1.10.0") < parse("2.0.0")
    assert parse("1.5.0-alpha1") < parse("1.5.0-beta1") < parse("1.5.0-beta2") < parse("1.5.0-rc1") < parse("1.5.0")
    assert parse("20230913-112003/v1.14.0-gcb84623") == parse("1.14.0")
    for text in ("", None, "latest", "1.4", "1" * 5000 + ".0.0", "1.0.0-beta" + "9" * 5000):
        with pytest.raises(ShellyError):  # also a number too long to convert (never a ValueError)
            parse(text)


@pytest.mark.parametrize(("origin", "kept"), [
    ("http://192.168.1.10", True),
    ("http://192.168.1.10:8080", True),
    ("https://192.168.1.10:443", True),
    ("http://[fd00::10]:80", True),
    ("https://192.168.1.10:8443", False),     # HTTPS only at port 443
    ("http://8.8.8.8", False),                # outside the private networks
    ("http://127.0.0.1", False),
    ("http://shelly.local", False),           # a host name, not an address
    ("http://user:pw@192.168.1.10", False),
    ("http://192.168.1.10/path", False),
    ("http://192.168.1.10?x=1", False),
    ("ftp://192.168.1.10", False),
    ("http://192.168.1.10:99999", False),
    (None, False),
    ("http://172.30.32.1", False),            # the internal network of Home Assistant
    ("https://172.30.33.5:443", False),
    ("http://172.30.34.1", True),             # next to it: a usual private address
])
def test_lan_origin(origin, kept):
    """Origins read from the state file: only http(s)://<IP inside LAN_NETWORKS> is kept,
    never one of Home Assistant itself."""
    assert shelly_net.lan_origin(origin) is kept


# ---------------------------------------------------------------- Strict patterns


def test_file_names_and_options_take_no_trailing_line_break(tmp_path):
    """A value followed by a line break is not the value: file names, check time
    and Gen1 types are compared as a whole."""
    name = "a" * 64 + ".zip"
    (tmp_path / name).write_bytes(b"x")
    assert shelly_cloud.file_sha256(tmp_path, name) == hashlib.sha256(b"x").hexdigest()
    with pytest.raises(ShellyError):
        shelly_cloud.file_sha256(tmp_path, name + "\n")
    for changes in ({"check_time": "02:45\n"}, {"download_base_url": "http://192.168.1.2:8098\n"}):
        with pytest.raises(ValueError):
            app_options.merge(OPTIONS, changes)


# Cases shared with the Settings tab check (qa/features/download_url.py): url, the server's verdict
# (ok, private, format, parts) and the hint the Settings tab shows while typing
URL_CASES = json.loads((Path(__file__).parent / "download_url_cases.json").read_text())
URL_ERRORS = {"private": app_options.DOWNLOAD_BASE_NOT_PRIVATE, "format": app_options.DOWNLOAD_BASE_FORMAT,
              "parts": app_options.DOWNLOAD_BASE_PARTS}


@pytest.mark.parametrize("case", URL_CASES, ids=lambda c: ascii(c["url"]))
def test_download_base_url_cases(case):
    """Allow-list: a private IP address or an ASCII host name, no credentials, query or fragment,
    nothing but printable ASCII without spaces. IP addresses in disguise (number forms) are refused."""
    if case["server"] == "ok":
        assert app_options.merge(OPTIONS, {"download_base_url": case["url"]})[0]["download_base_url"] == case["url"]
        assert app_options.download_base_problem(case["url"]) is None
    else:
        with pytest.raises(ValueError) as err:
            app_options.merge(OPTIONS, {"download_base_url": case["url"]})
        assert str(err.value) == URL_ERRORS[case["server"]]


def test_empty_download_base_url_removes_the_option():
    """An empty input unsets the optional option instead of being validated."""
    new, changed = app_options.merge(OPTIONS, {"download_base_url": ""})
    assert changed == ["download_base_url"] and "download_base_url" not in new


def test_download_base_url_wrong_types_and_length():
    """Only a string of at most 200 characters is an address."""
    for value in (5, ["http://192.168.1.2"], True, "http://192.168.1.2/" + "a" * 200):
        with pytest.raises(ValueError):
            app_options.merge(OPTIONS, {"download_base_url": value})


def test_stored_download_base_problem():
    """A stored value is judged by the same address rules, even if the Supervisor accepted it."""
    assert app_options.download_base_problem("http://203.0.113.10:8098") == app_options.DOWNLOAD_BASE_NOT_PRIVATE
    assert app_options.download_base_problem("http://8.8.8.8\u00a0") == app_options.DOWNLOAD_BASE_FORMAT
    assert app_options.download_base_problem("http://[fe80::1%eth0]") == app_options.DOWNLOAD_BASE_FORMAT
    assert app_options.download_base_problem("http://[fd00::1") == app_options.DOWNLOAD_BASE_FORMAT  # urlsplit raises
    assert app_options.download_base_problem("http://192.168.1.2:8098") is None
    assert app_options.download_base_problem("http://ha.example.com") is None


# ---------------------------------------------------------------- ZIP archives


def zip_bytes(entries=3):
    """A small ZIP with the given number of entries."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for i in range(entries):
            archive.writestr(f"file-{i}.bin", b"x")
    return buf.getvalue()


def test_zip_directory_limit(tmp_path, monkeypatch):
    """The list of entries is measured before zipfile reads it: an oversized list, a
    ZIP64 archive and a file that is no ZIP are refused."""
    path = tmp_path / "a.zip"
    path.write_bytes(zip_bytes())
    store_transfer.check_directory(path)
    data = zip_bytes(200)
    path.write_bytes(data)
    monkeypatch.setattr(store_transfer, "MAX_DIRECTORY", 1000)
    with pytest.raises(TransferError, match="too many files"):
        store_transfer.check_directory(path)
    with pytest.raises(TransferError, match="too many files"):
        store_transfer.read_export(path, "PASSWORD")
    monkeypatch.undo()
    end = data.rfind(store_transfer.ZIP_END)
    path.write_bytes(data[:end] + store_transfer.ZIP64_LOCATOR + bytes(16) + data[end:])
    with pytest.raises(TransferError, match="ZIP64"):
        store_transfer.check_directory(path)
    for content in (b"", b"no archive at all", store_transfer.ZIP_END + b"\0" * 5):
        path.write_bytes(content)
        with pytest.raises(TransferError, match="no ZIP"):
            store_transfer.check_directory(path)


def zip64_with_comment(comment: int) -> bytes:
    """A ZIP64 archive (locator before the end record) whose end record carries a
    comment of the given length, built from a normal one-entry ZIP."""
    data = zip_bytes()
    end = data.rfind(store_transfer.ZIP_END)
    record = bytearray(data[end : end + store_transfer.ZIP_END_SIZE])
    struct.pack_into("<H", record, 20, comment)
    locator = store_transfer.ZIP64_LOCATOR + bytes(16)
    return data[:end] + locator + bytes(record) + b"c" * comment


def test_zip64_is_refused_behind_a_long_comment(tmp_path):
    """A long archive comment does not hide the ZIP64 locator, and ZIP64 markers in
    the end record are refused as well."""
    path = tmp_path / "a.zip"
    for comment in (65516, 65534, 65535):
        path.write_bytes(zip64_with_comment(comment))
        with pytest.raises(TransferError, match="ZIP64"):
            store_transfer.check_directory(path)
    data = zip_bytes()
    end = data.rfind(store_transfer.ZIP_END)
    for offset, fmt, value in ((10, "<H", 0xFFFF), (8, "<H", 0xFFFF), (12, "<L", 0xFFFFFFFF), (16, "<L", 0xFFFFFFFF)):
        changed = bytearray(data)
        struct.pack_into(fmt, changed, end + offset, value)
        path.write_bytes(bytes(changed))
        with pytest.raises(TransferError, match="ZIP64"):
            store_transfer.check_directory(path)
    path.write_bytes(data[:end] + data[end : end + 20] + struct.pack("<H", 65535) + b"c" * 65535)
    store_transfer.check_directory(path)


async def test_device_address_problems_have_a_reason(monkeypatch):
    """No usable address in the registry: AddressError with the reason (missing, a
    host name that does not resolve, an address outside the private networks)."""
    for url in (None, "", "https://192.168.1.5:8443/", "https://user:pw@192.168.1.5/", "http://user:pw@192.168.1.5/",
                "http://[::1", "ftp://192.168.1.5/"):
        with pytest.raises(shelly_net.AddressError) as err:
            await shelly_net.resolve_device_origin(url)
        assert err.value.reason == shelly_net.ADDRESS_MISSING
    with pytest.raises(shelly_net.AddressError) as err:
        await shelly_net.resolve_device_origin("http://8.8.8.8/")
    assert err.value.reason == shelly_net.ADDRESS_NOT_PRIVATE
    loop = asyncio.get_running_loop()

    async def unresolved(*_args, **_kwargs):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(loop, "getaddrinfo", unresolved)
    with pytest.raises(shelly_net.AddressError) as err:
        await shelly_net.resolve_device_origin("http://garage.local/")
    assert err.value.reason == shelly_net.ADDRESS_UNRESOLVED and "garage.local" in str(err.value)


def test_local_host_name_of_the_device_id():
    """<device id>.local only for an ID that is a valid host label (lower case)."""
    assert shelly_net.local_host_name("shellyplus1pm-A0DD6C29C3E0") == "shellyplus1pm-a0dd6c29c3e0.local"
    assert shelly_net.local_host_name("shelly1-B929CC") == "shelly1-b929cc.local"
    for bad in (None, "", "-x", "a.b", "a b", "x" * 64, "evil/..", "é"):
        assert shelly_net.local_host_name(bad) is None


def test_host_name_of_the_registry_entry():
    """Host name column: the host name of configuration_url, never an IP address."""
    assert shelly_net.host_name_of("http://shellyplus1-abc.local/") == "shellyplus1-abc.local"
    assert shelly_net.host_name_of("http://192.168.1.5:8080/") is None
    assert shelly_net.host_name_of("http://[fd00::5]/") is None
    assert shelly_net.host_name_of(None) is None and shelly_net.host_name_of("http://[::1") is None


async def test_battery_sensors_of_the_entity_registry(net, monkeypatch):
    """Battery hint of HA: sensor entities of the Shelly integration whose unique ID ends
    in -battery (Gen1 device_0, Gen2+ devicepower:0), reused for HA_CACHE_S; a failed
    request gives no hint and is not kept (the next request is answered again)."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    entities = [
        {"platform": "shelly", "entity_id": "sensor.ht_battery", "unique_id": "AABB-devicepower:0-battery", "device_id": "d1"},
        {"platform": "shelly", "entity_id": "sensor.dw_battery", "unique_id": "AABB-device_0-battery", "device_id": "d2"},
        {"platform": "shelly", "entity_id": "binary_sensor.x_battery", "unique_id": "C-x-battery", "device_id": "d3"},
        {"platform": "shelly", "entity_id": "sensor.trv_battery", "unique_id": "C-blutrv:200-blutrv_battery", "device_id": "d4"},
        {"platform": "zha", "entity_id": "sensor.z_battery", "unique_id": "z-battery", "device_id": "d5"},
        {"platform": "shelly", "entity_id": "sensor.y_battery", "unique_id": "y-battery", "device_id": None},
    ]

    calls = []

    async def answer(request):
        assert request == "config/entity_registry/list"
        calls.append(request)
        return entities

    m._ha_list = answer
    assert await m._battery_devices() == {"d1", "d2"}
    assert await m._battery_devices() == {"d1", "d2"} and len(calls) == 1   # reused

    async def failing(_request):
        raise ShellyError("no connection")

    monkeypatch.setattr(manager_core, "HA_CACHE_S", 0)   # the kept answer is out of time
    m._ha_list = failing
    assert await m._battery_devices() == set()
    monkeypatch.setattr(manager_core, "HA_CACHE_S", 60)   # the failure stored nothing, the old answer is gone
    m._ha_list = answer
    assert await m._battery_devices() == {"d1", "d2"} and len(calls) == 2


async def test_entity_registry_is_filtered_while_it_is_read():
    """HaConnection keeps of the entity registry only the battery sensors of the Shelly
    integration; the answer of any other request stays as it is, also with the same fields."""
    keep = {"platform": "shelly", "entity_id": "sensor.ht_battery", "unique_id": "AABB-devicepower:0-battery",
            "device_id": "d1", "options": {"conversation": {"should_expose": True}}}
    entities = [
        keep,
        {**keep, "platform": "zha"},
        {**keep, "unique_id": "AABB-switch:0-power"},
        {**keep, "unique_id": 5},
        {**keep, "entity_id": "binary_sensor.ht_battery"},
        {**keep, "entity_id": None},
        {**keep, "device_id": None},
        {"entity_id": "light.x", "unique_id": "x", "options": {}},
        "text",
        {"unknown": 1},
    ]
    sent = []

    class Socket:
        """Answers every request with the entities above."""

        closed = False

        async def send_json(self, data):
            sent.append(data)

        async def receive(self, timeout):
            answer = {"id": sent[-1]["id"], "type": "result", "success": True, "result": entities}
            return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(answer), None)

        async def close(self):
            self.closed = True

    connection = manager_core.HaConnection(None, "t", None)
    connection._ws = Socket()
    assert await connection.request("config/entity_registry/list") == [keep, "text", {"unknown": 1}]
    assert await connection.request("config/device_registry/list") == entities
    assert [manager_core.battery_sensor(e) for e in entities] == [True] + [False] * 9
