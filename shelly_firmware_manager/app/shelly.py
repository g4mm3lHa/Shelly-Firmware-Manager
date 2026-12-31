"""Access to Shelly devices: shared helpers, authentication, device requests, settings.

All functions are stateless and receive the shared aiohttp session. Device addresses
come from shelly_net (private networks only), the manufacturer's servers are reached
through shelly_cloud; both build on the errors and text helpers defined here.

Security:
- Devices are only contacted at the origin pinned by shelly_net.resolve_device_origin
  (private IP, no DNS rebinding); redirects are never followed and
  every answer is size-limited (MAX_DEVICE_BODY, MAX_WS_FRAME). A redirect of an http
  origin to HTTPS (the device's Enhanced Security) raises HttpsRequiredError, any other
  redirect names its HTTP status; the redirect target is never shown or logged.
- An https origin is only contacted with the certificate pin of device_tls (ssl_for):
  without a pin CertificateUntrustedError is raised before any connection is opened,
  a certificate other than the pinned one raises CertificateChangedError. Verification
  is never switched off without a pin.
- Device authentication: Gen1 Basic Auth (user "admin" or the stored Gen1 user
  name), Gen2+ Digest Auth (SHA-256, user "admin"). Credentials are only sent in the
  scheme matching the device's generation (no downgrade from Digest to Basic, no MD5,
  no Digest without qop "auth") and only after a challenge; a rejected password is not tried twice.
  Each signed request answers a fresh challenge (no nonce is reused): normally the one to
  itself sent unsigned; a body that may travel only once (the private key of the device's
  HTTPS certificate over plain HTTP, put_server_key) answers the challenge to a cheap
  unsigned request sent right before it (_challenge) and is never sent a second time.
  The only repeat of a signed request: a refusal that marks the nonce as expired
  (stale=true – the password was right, e.g. the device restarted or its clock jumped)
  is answered once more, signed for the new nonce with the same SHA-256 digest; a second
  refusal is a rejected password (never for a body that may travel only once).
- Sign-in block of firmware 2.0+ (HTTP 429, on the WebSocket an RPC error with code
  429) while credentials are stored: AuthBlockedError. Only a request sent without
  credentials is sent again, once, after AUTH_BLOCK_WAIT_S (the short block while the
  device's table of open sign-ins is full); a signed request answered with 429 is
  never repeated, so a retry never counts as a failed attempt. Without stored
  credentials a 429 is an ordinary refused request and is not repeated.
- Values written to a device (name, NTP server, power-on action, AP/Bluetooth
  switch, password protection) are validated against strict patterns or the
  options the device itself reported. Gen1 passwords are sent as query
  parameters (documented API); errors raised here never contain the URL (a connection
  timeout names the origin only).
- Gen2+ installations use the device's RPC WebSocket at the same pinned origin
  (OtaChannel, ws:// or wss:// with the same pin): no redirects (one of an http origin
  to HTTPS/WSS raises HttpsRequiredError), frame size limit, SHA-256 Digest auth only.
"""

import asyncio
import base64
import contextlib
import datetime
import hashlib
import hmac
import json
import math
import re
import secrets
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Literal, TypeGuard

import aiohttp
import device_tls
from tls import FingerprintSet
from yarl import URL

# Build date at the start of a Gen2+ build_id ("20241011-114455/1.4.4-g6d2a586") or a Gen1
# version text ("20230913-112003/v1.14.0-gcb84623"): YYYYMMDD-HHMMSS
BUILD_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})-\d{6}(?:/|$)")
_ERROR_LABEL_RE = re.compile(r"\b(?:message|url)=(?=['\"])")  # labels of aiohttp's ClientResponseError
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)(\d+))?")

# Time limit of one HTTP request to a device. The connection (TCP and TLS) has its own,
# shorter limit: a request whose connection is not made in time raises aiohttp's
# ConnectionTimeoutError (nothing was sent), any later timeout a plain TimeoutError
DEVICE_TIMEOUT = aiohttp.ClientTimeout(total=15, sock_connect=10)
# Latest time (epoch seconds, 3000-01-01 UTC) taken from a file of the app (usable_time):
# far beyond any real time, well inside what datetime can show in every time zone
TIME_MAX = 32_503_680_000
MAX_DEVICE_BODY = 1024 * 1024  # upper limit for a device response
AUTH_USER = "admin"  # fixed user name of Gen2+ devices, also the default user name of Gen1 devices
DIGEST_PARAM_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^,\s]*))')
# auth_domain of a Gen2+ /shelly answer accepted as a Digest realm: 1-64 letters, digits, hyphens
AUTH_DOMAIN_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# Wait before a request without credentials is sent once more after an HTTP 429: firmware
# 2.0+ answers 429 to new sign-ins for about 2 s while its table of open sign-ins is full;
# 2.5 s lies just past that window
AUTH_BLOCK_WAIT_S = 2.5
# HTTP statuses of a redirect (the set aiohttp itself follows); a device answer with one
# of them is never followed and never read as an answer
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Schemes of a redirect target that mean the device only speaks HTTPS (Enhanced Security)
SECURE_SCHEMES = ("https://", "wss://")
# Value of the stale parameter of a Digest challenge (HTTP) or of the stale field of a
# WebSocket challenge that marks only the nonce as expired, not the password as wrong
STALE_TRUE = "true"
# Message of a device that asks for a password while none is stored for it (AuthError)
PASSWORD_NEEDED = "The Shelly requires a password – store it in the device's password dialog"  # noqa: S105
# Message of a device that redirects plain HTTP to HTTPS (HttpsRequiredError)
HTTPS_REQUIRED = "The Shelly requires HTTPS – check the device again so the app switches to HTTPS"
# Message of an https device without a trusted certificate (CertificateUntrustedError)
CERT_UNTRUSTED = (
    "The Shelly only accepts HTTPS and its certificate is not trusted yet – review it in the device's status"
)
# Message of an https device that presents another certificate than the pinned one (CertificateChangedError)
CERT_CHANGED = (
    "The Shelly presents a different certificate than the one you trusted – nothing is checked, installed or "
    "backed up until you decide"
)
# Message of a device that no longer answers over HTTPS (HttpsGoneError): a pinned one at a new
# address, or HTTPS switched off on the device (nothing is sent to it over plain HTTP)
HTTPS_GONE = "The Shelly no longer answers over HTTPS – nothing is sent over HTTP until you decide"
# Message of an answer at the address of a known device from a device with another MAC address
# or generation (OtherDeviceError): nothing else is sent to it and the known entry stays
ANOTHER_SHELLY = "Another Shelly answers at this address"

# Gen2+ RPC over WebSocket (used during an installation to receive the OTA events)
OTA_WS_CONNECT_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10)
# Opening the WebSocket as a whole (TCP, TLS and the answer to the upgrade request), as long
# as one HTTP request to a device (DEVICE_TIMEOUT): nothing is sent before, so the update
# command then goes over HTTP
OTA_WS_OPEN_S = 15
OTA_WS_ANSWER_S = 15  # wait for the answer to Shelly.Update (and the auth round trip)
# Longest wait for the next frame with a JSON object on an open WebSocket (binary frames and
# invalid JSON do not end it). Above every limit the installation applies to a
# silent device (no progress 60 s, 120 s with a weak Wi-Fi signal; restart 30 s; target version
# 90 s after it; second pass of a two-step update 180 s): by then the installation has ended
# or no longer follows the events, so this limit never cuts one that is still running
OTA_WS_IDLE_S = 300
MAX_WS_FRAME = 64 * 1024  # upper limit for one WebSocket frame from the device
OTA_EVENTS = ("ota_begin", "ota_progress", "ota_success", "ota_error")
WS_HA2_INPUT = "dummy_method:dummy_uri"  # fixed HA2 input of the WebSocket Digest auth

# Device settings that can be edited in the UI
NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,64}$")  # printable, max. 64 characters
NTP_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(:\d{1,5})?$")  # host[:port]
# Access point of a Gen2+ Shelly (Wifi.SetConfig "ap"): network name of up to 29
# characters (None = the default name, the device ID), protected with a password or
# open; the password is write-only on the device and only passed through by this app
AP_SSID_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,29}$")
# WPA2 passphrase: 8 to 63 printable ASCII characters (no umlauts or accents: their byte
# length differs and some phones and PCs cannot connect then)
AP_PASSWORD_RE = re.compile(r"^[\x20-\x7e]{8,63}$")
AP_PASSWORD_BAD_RE = re.compile(r"[^\x20-\x7e]")  # first character outside printable ASCII
AP_SECURITY = ("keep", "password", "open")  # keep: the protection the access point has now
# Gen2+: config key prefix -> (RPC namespace, documented "initial_state" values)
GEN2_OUTPUTS = {
    "switch": ("Switch", ("off", "on", "restore_last", "match_input")),
    "light": ("Light", ("off", "on", "restore_last")),
    "rgb": ("RGB", ("off", "on", "restore_last")),
    "rgbw": ("RGBW", ("off", "on", "restore_last")),
    "cct": ("CCT", ("off", "on", "restore_last")),
}
# Gen1: "default_state" values; "switch" (follow input) only where the device has an input
GEN1_STATES = ("off", "on", "last")
GEN1_OUTPUT_KINDS = ("relay", "light", "color", "white")  # /settings/<kind>/<index>
# Gen1 types (prefixes) that report mode "white" but have only /settings/light/<i>:
# Dimmer 1/2, Duo, Vintage. RGBW2 and the Bulbs use /settings/color|white/<i> by mode.
GEN1_LIGHT_ONLY = ("SHDM", "SHBDUO", "SHVIN")


class ShellyError(RuntimeError):
    """Expected error – shown to the user as a message."""


class AuthError(ShellyError):
    """The device requires a password or rejected the stored one (severity: error)."""


class AuthBlockedError(AuthError):
    """The device temporarily blocks sign-ins (HTTP 429: too many failed attempts or too
    many open sign-ins, firmware 2.0+); nothing was executed.

    A subclass of AuthError: every caller that stops at a refused password stops here
    as well instead of sending more requests, and the severity is an error."""


def _blocked() -> AuthBlockedError:
    """The error of a device that blocks sign-ins (the one place of its text)."""
    return AuthBlockedError(
        "The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again"
    )


class HttpsRequiredError(ShellyError):
    """A device reached at an http origin redirects plain HTTP to HTTPS (severity: error).

    Gen2+ Enhanced Security: always on for Shellys shipped with firmware 2.0 or later;
    an older one does it once Enhanced Security is switched on and an HTTPS certificate
    is installed. The redirect is never followed; the device is reached over HTTPS only
    at its https origin ('https://<ip>:443') with a trusted certificate."""


class CertificateUntrustedError(ShellyError):
    """The device has an https origin but no trusted certificate (no pin): nothing was
    sent, no connection was opened. Not a connection error: the device is not
    "unreachable", the user has to review its certificate."""

    # The certificate the device presents was read already during this attempt (kept as
    # tls_seen by the caller); ManagerCore._note_certificate does not read it again
    certificate_read: bool = False


class CertificateChangedError(ShellyError):
    """The device presented a certificate other than the pinned one: the connection was
    dropped after the handshake, nothing was sent. presented is the SHA-256 of the
    certificate it presented (None if unknown). Not a connection error."""

    def __init__(self, message: str, presented: bytes | None = None) -> None:
        """Error with its text and the SHA-256 of the presented certificate."""
        super().__init__(message)
        self.presented = presented


def ssl_for(origin: str) -> FingerprintSet | Literal[True]:
    """The ssl parameter for a request to a device origin.

    http origin: True (aiohttp ignores it for plain HTTP). https origin: its pinned
    FingerprintSet from device_tls (CA chain and host name are not checked, only the
    pin); without a pin CertificateUntrustedError, before anything is opened. Any other
    scheme: ShellyError (no usable device address)."""
    scheme = origin.partition("://")[0].lower()
    if scheme == "http":
        return True
    if scheme == "https":
        pin = device_tls.pin_for(origin)
        if pin is None:
            raise CertificateUntrustedError(CERT_UNTRUSTED)
        return pin
    raise ShellyError("Invalid device address")


def _certificate_changed(err: aiohttp.ServerFingerprintMismatch) -> CertificateChangedError:
    """CertificateChangedError for aiohttp's fingerprint mismatch (keeps the presented digest)."""
    return CertificateChangedError(CERT_CHANGED, presented=err.got)


class HttpsGoneError(ShellyError):
    """A device with a pinned certificate no longer answers over HTTPS (refused
    connection or failed TLS handshake at its new address), or a device at its https
    origin, pinned or not, switched HTTPS off. Nothing is sent to it over plain HTTP until the user decides; not a
    connection error (severity: error)."""


class OtherDeviceError(ShellyError):
    """The device that answers at the address of a known device reports another MAC address
    or another generation: it is not that device. Nothing else (no credentials) is sent to it;
    not a connection error (severity: error)."""


class UnsupportedError(ShellyError):
    """The device does not provide the requested method/endpoint (not an outage)."""


class DeviceError(ShellyError):
    """A Gen2+ device answered an RPC call with an error object: its text (device_error)
    as the message, its numeric code (None if it sent none) for the callers that tell
    errors apart by it, and the device's own message (cleaned like plain)."""

    def __init__(self, text: str, code: int | None, detail: str) -> None:
        """Error with its text, the device's code and the device's message."""
        super().__init__(text)
        self.code = code
        self.detail = detail


class RejectedError(ShellyError):
    """The device answered with an HTTP error status and no RPC error object (text "Shelly
    rejected the request (HTTP <status>)"); status is that HTTP status for the callers that
    tell refusals apart by it (e.g. 413: the request body is too large for the device)."""

    def __init__(self, status: int) -> None:
        """Error with its text and the HTTP status of the answer."""
        super().__init__(f"Shelly rejected the request (HTTP {status})")
        self.status = status


class UnreadableAnswerError(ShellyError):
    """The device answered a request with something that is no valid answer (no JSON object):
    whether it carried the request out is not known."""


class OtaError(ShellyError):
    """The device reported a failed update (Gen2+ event ota_error)."""


class ChannelUnavailable(Exception):  # not an error of the device, hence no "Error" suffix
    """The WebSocket could not send the update command (nothing reached the device)."""


# Feature state values stored per device besides True (on/active) and False:
UNSUPPORTED = "unsupported"  # the device/firmware does not offer the feature
# Bluetooth of Gen2+ firmware 2.0.0 and later: the global switch ble.enable was removed and
# the Shelly turns Bluetooth on by itself when needed (see _ble_state)
AUTO = "auto"
# None = unknown (not read yet, or the last read failed) – never shown as "off"


def clip(value: object, limit: int = 200) -> str:
    """Limit external values before they are stored or displayed."""
    return str(value if value is not None else "")[:limit]


def plain(value: object, limit: int = 200) -> str:
    """clip for device texts that also leave the app's own UI (Home Assistant
    notification, log lines): control and format characters (line breaks, escape
    sequences, bidi overrides …) and line/paragraph separators are removed."""
    return "".join(c for c in clip(value, limit) if unicodedata.category(c)[0] != "C" and c not in "\u2028\u2029")


def device_error(error: object) -> str:
    """Readable text of the error object of a Gen2+ answer ({"code": -113, "message":
    "…"}): the device's message with its code, e.g. "Internal error: … (code -113)";
    anything else as it came. A message that starts with the same code ("-104: Timed
    out") loses that prefix, so the code is shown once. Device text, so cleaned like
    plain (it reaches log lines)."""
    if not isinstance(error, dict):
        return plain(error)
    message, code = plain(error.get("message"), 160).strip(), error.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        return message or plain(error)
    message = message.removeprefix(f"{code}:").lstrip()  # the message itself is already stripped
    return f"{message} (code {code})" if message else f"code {code}"


def parse_json(text: str | bytes, finite: bool = False) -> Any:
    """json.loads for data from outside and for the app's own files below /data: a value
    nested too deeply raises a RecursionError in json, which is turned into the ValueError
    of invalid JSON. finite (the app's files): a number that is not finite (NaN, Infinity,
    or too large for a float such as 1e999) is read as None, so it never reaches a
    calculation or an answer of the API."""
    try:
        if finite:
            return json.loads(text, parse_constant=_no_number, parse_float=_finite_float)
        return json.loads(text)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def _no_number(_text: str) -> None:
    """NaN, Infinity and -Infinity of a file of the app: no number (see parse_json)."""


def _finite_float(text: str) -> float | None:
    """A decimal number of a file of the app; None if it is not finite (see parse_json)."""
    value = float(text)
    return value if math.isfinite(value) else None


def usable_time(value: object) -> TypeGuard[float]:
    """True for a time read from a file of the app that can be used as epoch seconds: a
    number (not a bool) from 0 to TIME_MAX – never NaN, infinite or beyond what the date
    functions accept."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= TIME_MAX


def same_secret(given: object, expected: str) -> bool:
    """Constant-time comparison of a value from outside (token, seal) with the expected
    ASCII text; another type or a non-ASCII text is simply not equal (hmac refuses to
    compare non-ASCII strings with a TypeError)."""
    return isinstance(given, str) and given.isascii() and hmac.compare_digest(given, expected)


def error_text(err: object, limit: int = 200) -> str:
    """Text of an error for status messages and the log: the field labels of
    aiohttp's HTTP errors ("408, message='Request Timeout', url='https://…'") are
    dropped, the values – also the URL – stay; limited like clip."""
    return clip(_ERROR_LABEL_RE.sub("", str(err if err is not None else "")), limit)


def parse_version(text: object) -> tuple[int, int, int, int, int]:
    """Comparable tuple from Shelly version strings.

    Gen1: '20230913-112003/v1.14.0-gcb84623', Gen2+: '1.4.4' or '1.5.0-beta2'.
    Final versions rank higher than pre-releases of the same number. A text without a
    version, or with a number too long to convert, raises ShellyError.
    """
    match = VERSION_RE.search(str(text or ""))
    if not match:
        raise ShellyError(f"Unknown version format: {clip(text, 80)!r}")
    major, minor, patch, pre, pre_num = match.groups()
    rank = {"alpha": 0, "beta": 1, "rc": 2}.get(pre, 3)
    try:
        return int(major), int(minor), int(patch), rank, int(pre_num or 0)
    except ValueError:  # a number with more digits than Python converts (thousands)
        raise ShellyError(f"Unknown version format: {clip(text, 80)!r}") from None


# --------------------------------------------------------------------------- Responses


async def read_limited(resp: aiohttp.ClientResponse, limit: int, message: str) -> bytes:
    """Complete response body, aborting as soon as it exceeds limit bytes."""
    raw = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        raw += chunk
        if len(raw) > limit:
            raise ShellyError(message)
    return bytes(raw)


# --------------------------------------------------------------------------- Authentication


def _sha256(text: str) -> str:
    """Hex SHA-256 of a UTF-8 string (Digest Auth building block)."""
    return hashlib.sha256(text.encode()).hexdigest()


def gen2_ha1(realm: str, password: str) -> str:
    """HA1 of the Gen2+ Digest Auth: SHA-256('admin:<realm>:<password>'). The realm is
    the device's auth domain, which is normally its device ID (see Protection)."""
    return _sha256(f"{AUTH_USER}:{realm}:{password}")


@dataclass(frozen=True, slots=True)
class DeviceAuth:
    """Credentials for one device. The secrets are excluded from repr() so they
    can never end up in a log line or an error message by accident.

    gen1 uses user and password (Basic Auth). Gen2+ uses either a stored ha1 bound
    to realm (the device's auth domain, normally its device ID) or a plain password
    from which HA1 is derived; its user name is always "admin" (user is not used).
    A stored ha1 only answers a challenge of exactly that realm.
    """

    gen: int
    password: str | None = field(default=None, repr=False)
    ha1: str | None = field(default=None, repr=False)
    realm: str | None = None
    user: str = AUTH_USER  # Gen1 user name of Basic Auth

    def _ha1_for(self, realm: str) -> str:
        """HA1 for the realm of a challenge: a stored HA1 only for the device ID it belongs
        to (another realm is refused), else derived from the password."""
        if self.ha1:
            if realm != self.realm:
                raise ShellyError("Stored device password belongs to another device ID – enter it again")
            return self.ha1
        return gen2_ha1(realm, self.password or "")

    def authorization(self, challenge: str, method: str, uri: str) -> str:
        """Authorization header answering the device's WWW-Authenticate challenge."""
        scheme, _, params = challenge.partition(" ")
        if self.gen == 1:
            if scheme.lower() != "basic" or self.password is None:
                raise ShellyError("Unexpected authentication request from the Shelly")
            token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            return f"Basic {token}"
        # Gen2+: Digest with SHA-256 only – never fall back to Basic (plain password)
        values = {m[0].lower(): m[1] or m[2] for m in DIGEST_PARAM_RE.findall(params)}
        realm, nonce = values.get("realm", ""), values.get("nonce", "")
        if scheme.lower() != "digest" or values.get("algorithm", "SHA-256").upper() != "SHA-256":
            raise ShellyError("Unexpected authentication request from the Shelly")
        if not realm or not nonce or "auth" not in [q.strip() for q in values.get("qop", "auth").split(",")]:
            raise ShellyError("Incomplete authentication request from the Shelly")
        ha1 = self._ha1_for(realm)
        cnonce, nc = secrets.token_hex(8), "00000001"
        response = _sha256(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{_sha256(f'{method}:{uri}')}")
        return (
            f'Digest username="{AUTH_USER}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
            f'algorithm=SHA-256, qop=auth, nc={nc}, cnonce="{cnonce}", response="{response}"'
        )

    def ws_auth(self, challenge: object) -> dict[str, Any]:
        """"auth" object for Gen2+ RPC over WebSocket, answering a 401 challenge.

        Official Gen2 docs: the challenge is the JSON in error.message (auth_type
        "digest", nonce, realm = device ID, algorithm SHA-256); the response is
        SHA-256(ha1:nonce:nc:cnonce:auth:ha2) with ha2 = SHA-256("dummy_method:dummy_uri"),
        nc = "00000001" and a numeric cnonce. The same realm check and SHA-256-only
        rule as for HTTP apply (no downgrade)."""
        if self.gen == 1 or not isinstance(challenge, dict):
            raise ShellyError("Unexpected authentication request from the Shelly")
        if challenge.get("auth_type") != "digest" or str(challenge.get("algorithm", "SHA-256")).upper() != "SHA-256":
            raise ShellyError("Unexpected authentication request from the Shelly")
        realm, nonce = str(challenge.get("realm") or ""), challenge.get("nonce")
        if not realm or nonce in (None, "") or not isinstance(nonce, (str, int)) or isinstance(nonce, bool):
            raise ShellyError("Incomplete authentication request from the Shelly")
        ha1 = self._ha1_for(realm)
        cnonce, nc = secrets.randbelow(2**31), "00000001"
        response = _sha256(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{_sha256(WS_HA2_INPUT)}")
        return {
            "realm": realm,
            "username": AUTH_USER,
            "nonce": nonce,
            "cnonce": cnonce,
            "nc": nc,
            "response": response,
            "algorithm": "SHA-256",
        }


# Query of a device request: parameters by name, or pairs where a name repeats (Gen1 "urls[]")
Query = Mapping[str, str] | Sequence[tuple[str, str]]


def _redirect_error(status: int, location: str | None, secure: bool) -> ShellyError:
    """Error for a redirect answer of a device: HttpsRequiredError if the request was
    plain (secure False) and the target is HTTPS/WSS (the scheme only, compared without
    case), else a ShellyError naming the status. The target itself is never part of the
    text (it is device-controlled and may name an address outside the LAN)."""
    if not secure and _secure_target(location):
        return HttpsRequiredError(HTTPS_REQUIRED)
    return ShellyError(f"The Shelly answered with a redirect (HTTP {status}) – redirects are not followed")


def _secure_target(location: str | None) -> bool:
    """True if a redirect target (Location header) starts with https:// or wss://."""
    return (location or "").strip().lower().startswith(SECURE_SCHEMES)


@contextlib.contextmanager
def _origin_only_errors(url: URL) -> Iterator[None]:
    """Turns aiohttp's errors of a request to url into the app's: a certificate other than
    the pinned one into CertificateChangedError, a connection timeout into the same error
    naming the origin only (aiohttp names the whole URL, whose query can carry values written
    to the device: Gen1 passwords, action URLs with credentials)."""
    try:
        yield
    except aiohttp.ServerFingerprintMismatch as err:
        raise _certificate_changed(err) from None
    except aiohttp.ConnectionTimeoutError:
        raise aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url.origin()}") from None


def _stale(challenge: str) -> bool:
    """Whether a Gen2+ Digest challenge (WWW-Authenticate) carries stale=true: the device
    knew the password but no longer the nonce it was signed for (a restart in between, a
    jump of its clock). Any other scheme, or no such parameter, is False."""
    scheme, _, params = challenge.partition(" ")
    if scheme.lower() != "digest":
        return False
    values: dict[str, str] = {m[0].lower(): m[1] or m[2] for m in DIGEST_PARAM_RE.findall(params)}
    return values.get("stale", "").strip().lower() == STALE_TRUE


def _ws_stale(message: object) -> bool:
    """Whether the challenge of a WebSocket refusal with code 401 (JSON in error.message)
    marks only the nonce as expired: a field stale that is true or "true". Anything that is
    not such a JSON object is False."""
    try:
        challenge = parse_json(str(message or ""))
    except ValueError:
        return False
    stale = challenge.get("stale") if isinstance(challenge, dict) else None
    return stale is True or (isinstance(stale, str) and stale.strip().lower() == STALE_TRUE)


# Request whose answer tells whether the device asks for a password, and with which challenge
# (_challenge): read-only, protected on a protected Gen2+ device, small
CHALLENGE_BODY = {"id": 1, "method": "Shelly.GetStatus"}


async def _challenge(session: aiohttp.ClientSession, origin: str) -> str | None:
    """The WWW-Authenticate challenge of a Gen2+ device for the next signed request: one
    unsigned POST of CHALLENGE_BODY to /rpc. The challenge of a 401, None for any other
    answer (the device answered without asking for a password: the request that follows goes
    out unsigned, and if the device asks for one then, it is not repeated). Like _call: a redirect
    raises (_redirect_error), a 429 (the short block of new sign-ins) is waited for once
    (AUTH_BLOCK_WAIT_S), a second one raises AuthBlockedError. The body of the answer is
    never read."""
    url = URL(origin + "/rpc")
    pin = ssl_for(origin)
    with _origin_only_errors(url):
        for attempt in range(2):
            async with session.post(
                url, json=CHALLENGE_BODY, allow_redirects=False, timeout=DEVICE_TIMEOUT, ssl=pin
            ) as resp:
                if resp.status in REDIRECT_STATUSES:
                    raise _redirect_error(resp.status, resp.headers.get("Location"), url.scheme == "https")
                if resp.status == 401:
                    return resp.headers.get("WWW-Authenticate", "")
                if resp.status == 429 and attempt:
                    raise _blocked()
                if resp.status != 429:
                    return None
            await asyncio.sleep(AUTH_BLOCK_WAIT_S)
    raise _blocked()  # not reached


async def _call(
    session: aiohttp.ClientSession,
    origin: str,
    path: str,
    auth: DeviceAuth | None,
    params: Query | None = None,
    body: dict[str, Any] | None = None,
    once: bool = False,
    presigned: str | None = None,
) -> tuple[int, Any]:
    """One request to a device; answers an authentication challenge once.

    Returns (HTTP status, parsed JSON or None). Redirects are forbidden (they
    could lead out of the LAN): a redirect status raises before the body is read
    (HttpsRequiredError for a redirect of an http origin to HTTPS, see _redirect_error).
    The response size is limited. Order of the status checks: redirect first, then the
    sign-in block (429), then the password challenge (401).

    An https origin is reached only with its pin (ssl_for): CertificateUntrustedError
    without one (raised before any connection), CertificateChangedError if the device
    presents another certificate.

    A connection that is not made within the connection limit of DEVICE_TIMEOUT raises
    aiohttp's ConnectionTimeoutError naming only the origin (never the path or query).

    With credentials (auth not None) an HTTP 429 means the device blocks sign-ins:
    to a request sent without credentials (the device's short block of new sign-ins)
    the request is sent once more without credentials after AUTH_BLOCK_WAIT_S; a 429
    after that wait or to the signed request raises AuthBlockedError at once – a
    signed request is never repeated. Without credentials a 429 is returned like any
    other status (it can also be a busy endpoint, and the request may be a command).
    A 401 to the signed request whose challenge carries stale=true (_stale: the password
    was right, only the nonce had expired – e.g. the device restarted between the two
    requests) is answered exactly once more, signed for its new nonce with the same
    SHA-256 digest; a second 401 then is the rejected password. At most four requests:
    unsigned, unsigned after the wait, signed, signed again after a stale nonce.

    once: the request is sent exactly one time, whatever the answer – a 401 raises AuthError
    (PASSWORD_NEEDED without credentials, else "The Shelly rejected the password"; also with
    stale=true), a 429 with credentials AuthBlockedError, nothing is repeated. presigned (with once and
    credentials): the WWW-Authenticate challenge of a request sent just before (_challenge);
    the request carries the answer to it from the start (HA2 of its own method and URI).
    """
    pin = ssl_for(origin)
    url = URL(origin + path)
    if params:
        url = url.with_query(params)
    with _origin_only_errors(url):
        return await _exchange(session, url, auth, body, pin, once, presigned)


async def _exchange(
    session: aiohttp.ClientSession,
    url: URL,
    auth: DeviceAuth | None,
    body: dict[str, Any] | None,
    pin: FingerprintSet | Literal[True],
    once: bool = False,
    presigned: str | None = None,
) -> tuple[int, Any]:
    """The requests of one _call (see there, also for once and presigned) to url with the
    ssl parameter pin."""
    # Never an Origin or Referer header, neither here nor in the session: firmware 2.2.2 and
    # later rejects a request to /rpc that names another origin than the device (CSRF protection)
    method = "GET" if body is None else "POST"
    headers: dict[str, str] | None = None  # the Authorization header once credentials are sent
    if presigned is not None and auth is not None:
        headers = {"Authorization": auth.authorization(presigned, method, url.raw_path_qs)}
    waited = once  # the one wait after a 429 to a request without credentials is used (none with once)
    renewed = once  # the one signed repeat after a stale nonce is used (none with once)
    for _attempt in range(4):
        async with session.request(
            method,
            url,
            json=body,
            headers=headers,
            allow_redirects=False,
            timeout=DEVICE_TIMEOUT,
            ssl=pin,
        ) as resp:
            if resp.status in REDIRECT_STATUSES:
                raise _redirect_error(resp.status, resp.headers.get("Location"), url.scheme == "https")
            if resp.status == 429 and auth is not None:
                if headers is not None or waited:
                    raise _blocked()
                waited = True  # the response is closed before the wait
            elif resp.status == 401:
                challenge = resp.headers.get("WWW-Authenticate", "")
                if auth is None or once or (headers is not None and (renewed or not _stale(challenge))):
                    raise AuthError(PASSWORD_NEEDED if auth is None else "The Shelly rejected the password")
                if headers is not None:
                    renewed = True  # signed again once: the password was right, only the nonce had expired
                headers = {"Authorization": auth.authorization(challenge, method, url.raw_path_qs)}
                continue
            else:
                raw = await read_limited(resp, MAX_DEVICE_BODY, "Response from the device too large")
                try:
                    return resp.status, parse_json(raw.decode("utf-8", "replace"))
                except ValueError:
                    return resp.status, None
        await asyncio.sleep(AUTH_BLOCK_WAIT_S)
    raise ShellyError("Authentication with the Shelly failed")  # not reached


async def _device_json(
    session: aiohttp.ClientSession,
    origin: str,
    path: str,
    auth: DeviceAuth | None = None,
    params: Query | None = None,
) -> dict[str, Any]:
    """GET on the device; HTTP errors become a RejectedError (404: UnsupportedError), invalid
    JSON an UnreadableAnswerError."""
    status, data = await _call(session, origin, path, auth, params=params)
    if status == 404:
        raise UnsupportedError(f"Not supported by this device ({clip(path, 40)})")
    if status >= 400:
        raise RejectedError(status)
    if not isinstance(data, dict):
        raise UnreadableAnswerError("Invalid response from the device")
    return data


async def _rpc(
    session: aiohttp.ClientSession,
    origin: str,
    method: str,
    params: dict[str, Any] | None = None,
    auth: DeviceAuth | None = None,
    once: bool = False,
    presigned: str | None = None,
) -> dict[str, Any]:
    """Gen2+ JSON-RPC call; device errors become a DeviceError (a ShellyError) with the device's message and code,
    an HTTP error status without one a RejectedError. A method the device does not know (error code 404, or
    HTTP 404 without an error object) is an UnsupportedError. once, presigned: see _call."""
    body = {"id": 1, "method": method, "params": params or {}}
    status, result = await _call(session, origin, "/rpc", auth, body=body, once=once, presigned=presigned)
    if isinstance(result, dict) and result.get("error"):  # also sent with HTTP errors
        error = result["error"]
        if isinstance(error, dict) and error.get("code") == 404:  # "No handler for <method>"
            raise UnsupportedError(f"Not supported by this device ({clip(method, 40)})")
        code = error.get("code") if isinstance(error, dict) else None
        detail = plain(error.get("message"), 160) if isinstance(error, dict) else plain(error)
        number = code if isinstance(code, int) and not isinstance(code, bool) else None
        raise DeviceError(f"Device reports: {device_error(error)}", number, detail)
    if status == 404:
        raise UnsupportedError(f"Not supported by this device ({clip(method, 40)})")
    if status >= 400:
        raise RejectedError(status)
    if not isinstance(result, dict):
        raise UnreadableAnswerError("Invalid response from the device")
    answer = result.get("result")
    return answer if isinstance(answer, dict) else {}


# Device requests for shelly_backup (the same limits and error handling as everything here)
device_get = _device_json
device_rpc = _rpc


async def device_info(
    session: aiohttp.ClientSession,
    origin: str,
    auth_for: Callable[[int], DeviceAuth | None] | None = None,
    on_identity: Callable[[int, str | None, str], object] | None = None,
) -> dict[str, Any]:
    """Uniform device information for Gen1 and Gen2+.

    auth_for(gen) returns the credentials once the generation is known (/shelly
    itself never needs authentication). shelly_id is the Gen2+ device ID, which is
    the realm Shelly.SetAuth takes and normally also the Digest Auth realm (see
    Protection for the exception). on_identity(gen, shelly_id, mac) is called right
    after /shelly and before auth_for – so a device whose password is missing or wrong
    is still identified and a device password can be set for it, and a caller that
    raises there (e.g. OtherDeviceError for another MAC address) sends no credentials.

    The Gen2+ /shelly answer already is Shelly.GetDeviceInfo (id, mac, model,
    gen, fw_id, ver, app, auth_en), so the second request is only made if a field
    is missing. auth_enabled is the protection status reported by the device
    itself (Gen2+ auth_en, Gen1 auth; None if not reported) – never derived from
    stored credentials."""
    info = await _device_json(session, origin, "/shelly")
    gen = int_field(info, "gen", 1)
    if on_identity:
        on_identity(gen, plain(info.get("id"), 64) if gen >= 2 else None, plain(info.get("mac"), 32).upper())
    protected = info.get("auth_en" if gen >= 2 else "auth")
    protected = protected if isinstance(protected, bool) else None
    if gen >= 2 and not all(info.get(k) for k in ("app", "ver", "fw_id")):
        auth = auth_for(gen) if auth_for else None
        info = await _device_json(session, origin, "/rpc/Shelly.GetDeviceInfo", auth)
    try:
        return _identity(info, gen, protected)
    except (KeyError, TypeError, ValueError):  # a field is missing or has the wrong type
        raise ShellyError("Incomplete device information from the Shelly") from None


def int_field(data: dict[str, Any], key: str, default: int) -> int:
    """Integer field of a device or manufacturer answer; ShellyError if it is no number."""
    value = data.get(key) or default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ShellyError(f"Invalid value for {key!r} in the answer")
    try:
        return int(value)
    except ValueError:
        raise ShellyError(f"Invalid value for {key!r} in the answer") from None


def _identity(info: dict[str, Any], gen: int, protected: bool | None) -> dict[str, Any]:
    """Uniform identity fields from a /shelly or Shelly.GetDeviceInfo answer
    (raises KeyError/TypeError/ValueError if a required field is missing). The texts
    are cleaned like plain: they reach log lines and the activity log."""
    if gen >= 2:
        return {
            "auth_enabled": protected,
            "gen": int(info["gen"]),
            "shelly_id": plain(info.get("id"), 64),
            "type": plain(info["app"], 64),
            "model": plain(info.get("model"), 64),
            "mac": plain(info.get("mac"), 32).upper(),
            "version": plain(info["ver"], 64),
            "build": plain(info["fw_id"], 128),
        }
    return {
        "auth_enabled": protected,
        "gen": 1,
        "shelly_id": None,
        "type": plain(info["type"], 64),
        "model": plain(info["type"], 64),
        "mac": plain(info.get("mac"), 32).upper(),
        "version": plain(info["fw"], 128),
        "build": plain(info["fw"], 128),
    }


async def trigger_update(
    session: aiohttp.ClientSession, gen: int, origin: str, firmware_url: str, auth: DeviceAuth | None = None
) -> None:
    """Tells the device to load the firmware from firmware_url."""
    if gen == 1:
        await _device_json(session, origin, "/ota", auth, {"url": firmware_url})
    else:
        await _rpc(session, origin, "Shelly.Update", {"url": firmware_url}, auth)


async def _refuse_redirect(_session: object, _context: object, params: aiohttp.TraceRequestRedirectParams) -> None:
    """aiohttp trace hook: a redirect would lead away from the device – refuse it.

    aiohttp calls it before it follows anything. A redirect of a plain ws/http request
    to HTTPS/WSS raises HttpsRequiredError (defensive: such a device already fails the
    check over HTTP); the target is never part of the text."""
    secure = params.url.scheme in ("https", "wss")
    if not secure and _secure_target(params.response.headers.get("Location")):
        raise HttpsRequiredError(HTTPS_REQUIRED)
    raise ShellyError("The Shelly answered the WebSocket request with a redirect")


class OtaChannel:
    """Gen2+ installation over the device's RPC WebSocket (ws://<ip>:<port>/rpc for an
    http origin, wss://<ip>:443/rpc for an https origin).

    The official Gen2 API reports the update only as notifications of the sys
    component (ota_begin, ota_progress with progress_percent, ota_success,
    ota_error); there is no pollable OTA status and HTTP gets no notifications.
    The device sends notifications over the WebSocket once the client has sent a
    request with "src" – here the Shelly.Update command itself.

    Security: the URL is built from the pinned private-IP origin (no DNS); wss uses
    the origin's certificate pin like _call (no pin: CertificateUntrustedError from the
    constructor, another certificate: CertificateChangedError from __aenter__);
    redirects are refused (one of ws to HTTPS/WSS as HttpsRequiredError), frames are
    limited to MAX_WS_FRAME, no proxy from the environment, Digest auth only as
    SHA-256 (DeviceAuth.ws_auth); a sign-in block (code 429) is handled as over
    HTTP (see update). Only the event name, a clipped message and the percentage
    leave this class.

    Usage: async with OtaChannel(origin, auth) as ota:
               accepted = await ota.update(url)
               async for event in ota.events(): ...
    Connection errors raise from __aenter__; the caller may then fall back to HTTP
    (not after a certificate error: the HTTP request needs the same pin).
    """

    def __init__(self, origin: str, auth: DeviceAuth | None = None, headers: Any = None) -> None:
        """Prepare the channel; nothing is sent before 'async with'. Raises ShellyError
        for an origin that is neither http nor https and CertificateUntrustedError for an
        https origin without a pin."""
        scheme, _, rest = origin.partition("://")
        websocket = {"http": "ws", "https": "wss"}.get(scheme.lower())
        if websocket is None or not rest:
            raise ShellyError("Invalid device address")
        self.ssl = ssl_for(origin)
        self.url = f"{websocket}://{rest}/rpc"
        self.auth = auth
        self.headers = headers
        self.src = f"sfm-{secrets.token_hex(4)}"
        self.session: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self._early: list[dict[str, Any]] = []  # OTA events received while waiting for the command answer

    async def __aenter__(self) -> "OtaChannel":
        """Open the WebSocket (own short-lived session: redirects are refused)."""
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(_refuse_redirect)
        self.session = aiohttp.ClientSession(
            headers=self.headers, trust_env=False, timeout=OTA_WS_CONNECT_TIMEOUT, trace_configs=[trace]
        )
        try:
            async with asyncio.timeout(OTA_WS_OPEN_S):  # a device that never answers the upgrade
                # No origin= and no Origin or Referer in headers: firmware 2.2.2 and later rejects
                # a handshake on /rpc that names another origin than the device (see _exchange)
                self.ws = await self.session.ws_connect(
                    self.url, timeout=aiohttp.ClientWSTimeout(ws_close=5), max_msg_size=MAX_WS_FRAME, ssl=self.ssl
                )
        except aiohttp.ServerFingerprintMismatch as err:
            await self.session.close()
            raise _certificate_changed(err) from None
        except BaseException:
            await self.session.close()
            raise
        return self

    async def __aexit__(
        self, _type: type[BaseException] | None, _exc: BaseException | None, _tb: TracebackType | None
    ) -> None:
        """Close the WebSocket and its session."""
        try:
            if self.ws is not None:
                await self.ws.close()
        finally:
            if self.session is not None:
                await self.session.close()

    async def update(self, firmware_url: str) -> Literal[True] | None:
        """Send Shelly.Update. True if the device accepted it, None if no answer
        arrived in time (the update may still run – never send it twice).
        Raises AuthError/ShellyError if the device refused it (another refusal than a
        sign-in: DeviceError with the device's code, as over HTTP).

        The same sign-in rules as for HTTP (_call), with RPC error codes: code 401 to
        the unsigned frame is answered once with a signed frame, code 401 to the signed
        one raises "rejected the password" – unless its challenge marks only the nonce as
        expired (_ws_stale): then one more frame is signed for the new nonce with the same
        SHA-256 digest, and code 401 to that one is the rejected password. With credentials, code 429 to the unsigned
        frame is answered once with a new unsigned frame after AUTH_BLOCK_WAIT_S; code
        429 after that or to the signed frame raises AuthBlockedError. A frame refused
        with 401 or 429 was not executed, so a retry frame never runs the update twice.
        A retry frame that cannot be sent raises a ShellyError (nothing was installed);
        it never leads to the update command over HTTP (ChannelUnavailable is raised for
        the first frame only)."""
        params = {"url": firmware_url}
        ws = self._socket()
        try:
            await ws.send_json({"id": 1, "src": self.src, "method": "Shelly.Update", "params": params})
        except (aiohttp.ClientError, OSError, RuntimeError) as err:  # closed before sending
            raise ChannelUnavailable(type(err).__name__) from None
        signed = False  # a frame with credentials was sent
        waited = False  # the one wait after code 429 to an unsigned frame is used
        renewed = False  # the one signed repeat after a stale nonce is used
        for frame_id in (1, 2, 3, 4):  # unsigned, unsigned after the wait, signed, signed after a stale nonce
            answer = await self._answer(frame_id)
            if answer is None:
                return None
            error = answer.get("error")
            details = error if isinstance(error, dict) else {}
            code = details.get("code")
            retry: dict[str, Any] = {"id": frame_id + 1, "src": self.src, "method": "Shelly.Update", "params": params}
            if code == 429 and self.auth is not None:
                if signed or waited:
                    raise _blocked()
                waited = True
                await asyncio.sleep(AUTH_BLOCK_WAIT_S)
            elif code == 401:
                if self.auth is None:
                    raise AuthError(PASSWORD_NEEDED)
                if signed and (renewed or not _ws_stale(details.get("message"))):
                    raise AuthError("The Shelly rejected the password")
                try:
                    challenge = parse_json(str(details.get("message") or ""))
                except ValueError:
                    raise ShellyError("Invalid authentication request from the Shelly") from None
                retry["auth"] = self.auth.ws_auth(challenge)
                renewed = signed  # a signed frame refused for its expired nonce: this repeat is the only one
                signed = True
            elif error:
                # The same refusal as over HTTP (_rpc): its code tells the callers the cases apart
                number = code if isinstance(code, int) and not isinstance(code, bool) else None
                raise DeviceError(f"Device reports: {device_error(error)}", number, plain(details.get("message"), 160))
            else:
                return True
            try:
                await ws.send_json(retry)
            except (aiohttp.ClientError, OSError, RuntimeError):  # the connection ended: not over HTTP now
                raise ShellyError(
                    "Connection to the Shelly lost before the update command – nothing was installed"
                ) from None
        raise ShellyError("Authentication with the Shelly failed")  # not reached

    def _socket(self) -> aiohttp.ClientWebSocketResponse:
        """The open WebSocket; only valid inside 'async with'."""
        if self.ws is None:
            raise ChannelUnavailable("not connected")
        return self.ws

    async def _answer(self, frame_id: int) -> dict[str, Any] | None:
        """Answer frame with frame_id; OTA events arriving meanwhile are kept.
        None if no answer arrives within OTA_WS_ANSWER_S or the connection ends (the
        limit covers the whole wait, also a flood of frames that are no JSON object)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + OTA_WS_ANSWER_S
        while (left := deadline - loop.time()) > 0:
            try:
                async with asyncio.timeout(left):
                    frame = await self._receive()
            except TimeoutError:
                return None
            if frame is None:
                return None
            if frame.get("id") == frame_id and ("result" in frame or "error" in frame):
                return frame
            self._early.extend(_ota_events(frame))
        return None

    async def _receive(self) -> dict[str, Any] | None:
        """Next JSON object frame; None when the connection is closed. The callers
        limit the whole call (asyncio.timeout): other frames do not end the wait."""
        while True:
            msg = await self._socket().receive()
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR):
                    return None
                continue  # binary, ping/pong: not part of the RPC protocol
            try:
                frame = parse_json(msg.data)
            except ValueError:
                continue
            if isinstance(frame, dict):
                return frame

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """OTA events of the device until the connection ends (device restart).
        TimeoutError if no JSON object frame arrives within OTA_WS_IDLE_S."""
        while self._early:
            yield self._early.pop(0)
        while True:
            async with asyncio.timeout(OTA_WS_IDLE_S):
                frame = await self._receive()
            if frame is None:
                return
            for event in _ota_events(frame):
                yield event


def _ota_events(frame: dict[str, Any]) -> list[dict[str, Any]]:
    """OTA events of the sys component in a NotifyEvent frame, reduced to
    {"event", "msg", "progress"} (progress: 0–100 or None)."""
    params = frame.get("params") if frame.get("method") == "NotifyEvent" else None
    events = params.get("events") if isinstance(params, dict) else None
    result: list[dict[str, Any]] = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("component") != "sys" or event.get("event") not in OTA_EVENTS:
            continue
        progress = event.get("progress_percent")
        if (
            isinstance(progress, bool) or not isinstance(progress, (int, float))
            or (isinstance(progress, float) and not math.isfinite(progress))  # NaN or 1e999: no percentage
        ):
            progress = None
        else:
            progress = max(0, min(100, int(progress)))
        result.append({"event": event["event"], "msg": plain(event.get("msg"), 200), "progress": progress})
    return result


# --------------------------------------------------------------------------- Device settings


def _output(key: str, name: object, state: object, options: Iterable[str]) -> dict[str, Any]:
    """One output for the power-on dialog. The current value is always selectable."""
    text = clip(state, 32)
    options = list(options)
    return {
        "key": key,
        "name": clip(name, 64) or key,
        "aop": text,
        "options": options + ([text] if text and text not in options else []),
    }


def _ap_config(access_point: dict[str, Any]) -> dict[str, Any]:
    """Access point details of the form (never a password: the device does not return
    it): network name (None = default), whether it is open (None if not reported), and
    the range extender switch (None if the device has none)."""
    extender = access_point.get("range_extender")
    extender_on = extender.get("enable") if isinstance(extender, dict) else None
    is_open = access_point.get("is_open")
    return {
        "ssid": clip(access_point.get("ssid"), 29) or None,
        "open": is_open if isinstance(is_open, bool) else None,
        "range_extender": extender_on if isinstance(extender_on, bool) else None,
    }


def _valid_ap_config(value: object) -> dict[str, Any]:
    """Checks the access point form: {"enable", "ssid", "security", "password",
    "accept_open", "range_extender"}. Turning it off changes nothing else. An open
    access point needs accept_open; the password needs 8 to 63 printable ASCII
    characters (WPA2; anything else the Shelly decides, its refusal is shown in the
    form)."""
    if not isinstance(value, dict) or not isinstance(value.get("enable"), bool):
        raise ValueError("Invalid access point settings")
    if not value["enable"]:
        return {"enable": False}
    clean: dict[str, Any] = {"enable": True}
    if "ssid" in value:
        ssid = value["ssid"]
        if ssid is not None and (not isinstance(ssid, str) or not AP_SSID_RE.fullmatch(ssid.strip())):
            raise ValueError("Invalid network name (max. 29 printable characters)")
        clean["ssid"] = (ssid or "").strip() or None
    security = value.get("security")
    if security not in AP_SECURITY:
        raise ValueError("Invalid access point security")
    clean["security"] = security
    if security == "password":
        password = value.get("password")
        if not isinstance(password, str) or not password:
            raise ValueError("Enter a password for the access point")
        bad = AP_PASSWORD_BAD_RE.search(password)
        if bad:
            shown = bad.group() if bad.group().isprintable() else "?"  # an invisible character is not shown
            raise ValueError(f"The password contains a character the Shelly cannot use: {shown}")
        if not AP_PASSWORD_RE.fullmatch(password):
            raise ValueError("Invalid access point password (8 to 63 characters)")
        clean["password"] = password
    if security == "open" and value.get("accept_open") is not True:
        raise ValueError("Open access point not confirmed")
    if "range_extender" in value:
        if not isinstance(value["range_extender"], bool):
            raise ValueError("Invalid range extender (true or false)")
        clean["range_extender"] = value["range_extender"]
    return clean


def _ap_payload(ap_config: dict[str, Any]) -> dict[str, Any]:
    """The "ap" object of Wifi.SetConfig for a checked form: a password protects the
    access point, an open one gets none (null restores the open default)."""
    payload: dict[str, Any] = {"enable": ap_config["enable"]}
    if "ssid" in ap_config:
        payload["ssid"] = ap_config["ssid"]
    if ap_config.get("security") == "password":
        payload["pass"], payload["is_open"] = ap_config["password"], False
    elif ap_config.get("security") == "open":
        payload["pass"], payload["is_open"] = None, True
    if "range_extender" in ap_config:
        payload["range_extender"] = {"enable": ap_config["range_extender"]}
    return payload


def _flag(value: object) -> bool | str:
    """A reported on/off switch, else UNSUPPORTED (the device lacks the field)."""
    return value if isinstance(value, bool) else UNSUPPORTED


def _ble_state(ble: object) -> bool | str:
    """Bluetooth of a Gen2+ device from its config, told apart by the fields the device
    reports, not by version or model: the global switch ble.enable (firmware below
    2.0.0, also the Gen2 models that stay on 1.7.x) gives True/False as before; a ble
    component without "enable" is AUTO (firmware 2.0.0 removed the switch and turns
    Bluetooth on by itself when needed); no ble component is UNSUPPORTED. ble.rpc.enable
    is no global switch and is never taken for one."""
    if not isinstance(ble, dict):
        return UNSUPPORTED
    if "enable" not in ble:
        return AUTO
    return _flag(ble["enable"])


def build_date(text: object) -> str | None:
    """Build date "YYYY-MM-DD" from the start of a Gen2+ build ID or a Gen1 version
    text (see BUILD_DATE_RE); None if the text does not start with a valid date. The
    manufacturer's servers name no release date: the build date is the only one."""
    match = BUILD_DATE_RE.match(text) if isinstance(text, str) else None
    if not match:
        return None
    try:
        return datetime.date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return None


# Script that the Shelly integration of Home Assistant installs on a Gen2+ Shelly to use it
# as Bluetooth proxy (aioshelly BLE_SCRIPT_NAME); Home Assistant turns Bluetooth on again
# while it runs
BLE_PROXY_SCRIPT = "aioshelly_ble_integration"


async def _ble_proxy(session: aiohttp.ClientSession, origin: str, auth: DeviceAuth | None) -> bool | None:
    """True if Home Assistant's Bluetooth proxy script runs on the device (Script.List:
    name BLE_PROXY_SCRIPT, running), False if not or the device has no scripts, None
    if it could not be read; a sign-in block (AuthBlockedError) is raised."""
    try:
        data = await _rpc(session, origin, "Script.List", auth=auth)
    except UnsupportedError:
        return False
    except AuthBlockedError:  # a blocked device gets no further request in this read
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError):
        return None
    scripts = data.get("scripts")
    if not isinstance(scripts, list):
        return None
    return any(
        isinstance(e, dict) and e.get("name") == BLE_PROXY_SCRIPT and e.get("running") is True for e in scripts
    )


async def _cloud_connected(session: aiohttp.ClientSession, origin: str, auth: DeviceAuth | None) -> bool | None:
    """Gen2+: whether the device is connected to the Shelly cloud now (Cloud.GetStatus),
    None if it could not be read; a sign-in block (AuthBlockedError) is raised."""
    try:
        status = await _rpc(session, origin, "Cloud.GetStatus", auth=auth)
    except AuthBlockedError:  # a blocked device gets no further request in this read
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError):
        return None
    connected = status.get("connected")
    return connected if isinstance(connected, bool) else None


async def wifi_signal(
    session: aiohttp.ClientSession, gen: int, origin: str, auth: DeviceAuth | None = None
) -> int | None:
    """Wi-Fi signal of the device in dBm, read now (Gen2+ Wifi.GetStatus, Gen1 /status
    wifi_sta). None if the device is not connected over Wi-Fi (e.g. a Pro device on
    the cable, or no Wi-Fi at all); ShellyError if it is connected but reports no
    usable value (the dialog shows "unknown")."""
    if gen >= 2:
        try:
            status = await _rpc(session, origin, "Wifi.GetStatus", auth=auth)
        except UnsupportedError:
            return None
        connected = status.get("status") == "got ip"
    else:
        status = (await _device_json(session, origin, "/status", auth)).get("wifi_sta") or {}
        connected = isinstance(status, dict) and status.get("connected") is True
    if not connected:
        return None
    rssi = status.get("rssi") if isinstance(status, dict) else None
    if isinstance(rssi, bool) or not isinstance(rssi, (int, float)) or not -120 <= rssi <= 0:
        raise ShellyError("The device reported no usable Wi-Fi signal")  # shown as "unknown"
    return int(rssi)


def _rssi(status: object) -> int | None:
    """dBm of a Wi-Fi status object (Gen2+ wifi, Gen1 wifi_sta) while it is connected;
    None if not connected or no usable value."""
    if not isinstance(status, dict):
        return None
    connected = status.get("status") == "got ip" or status.get("connected") is True
    rssi = status.get("rssi")
    if not connected or isinstance(rssi, bool) or not isinstance(rssi, (int, float)) or not -120 <= rssi <= 0:
        return None
    return int(rssi)


# Gen2+ components whose status carries the device's own temperature (temperature.tC) and
# reports "overtemp" in errors: outputs of switches, covers and lights. Sensor components
# (temperature:n of an add-on or a sensor device) measure the surroundings and are left out
INTERNAL_TEMPERATURE_COMPONENTS = ("switch", "cover", "light", "rgb", "rgbw", "cct", "rgbcct")
TEMPERATURE_RANGE_C = (-40.0, 150.0)  # a plausible device temperature in °C (else the value is left out)


def _number(value: object, low: float, high: float) -> float | None:
    """value if it is a finite number from low to high (a bool, a text, NaN or infinity
    is refused), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        return None
    return float(value)


def _gen2_health(status: dict[str, Any]) -> dict[str, Any]:
    """Temperature, overtemperature and battery from a Gen2+ Shelly.GetStatus (see device_health)."""
    health: dict[str, Any] = {}
    temperatures: list[float] = []
    for key, component in status.items():
        if not isinstance(component, dict):
            continue
        kind = key.partition(":")[0]
        if kind in INTERNAL_TEMPERATURE_COMPONENTS:
            temperature = component.get("temperature")
            value = _number(temperature.get("tC"), *TEMPERATURE_RANGE_C) if isinstance(temperature, dict) else None
            if value is not None:
                temperatures.append(value)
            errors = component.get("errors")
            if isinstance(errors, list) and "overtemp" in errors:
                health["overtemp"] = True
        elif kind == "devicepower" and "battery" not in health:
            battery = component.get("battery")
            percent = _number(battery.get("percent"), 0, 100) if isinstance(battery, dict) else None
            if percent is not None:
                health["battery"] = int(percent)
    if temperatures:
        health["temperature"] = round(max(temperatures), 1)
    return health


def _gen1_health(status: dict[str, Any]) -> dict[str, Any]:
    """Temperature, overtemperature and battery from a Gen1 /status (see device_health)."""
    health: dict[str, Any] = {}
    temperature = _number(status.get("temperature"), *TEMPERATURE_RANGE_C)
    if temperature is not None:
        health["temperature"] = round(temperature, 1)
    if status.get("overtemperature") is True:
        health["overtemp"] = True
    battery = status.get("bat")
    percent = _number(battery.get("value"), 0, 100) if isinstance(battery, dict) else None
    if percent is not None:
        health["battery"] = int(percent)
    return health


async def device_health(
    session: aiohttp.ClientSession, gen: int, origin: str, auth: DeviceAuth | None = None
) -> dict[str, Any]:
    """Health of the device, read now in one request (Gen2+ Shelly.GetStatus, Gen1 /status).

    Returns only the values the device reports in a plausible range:
    "rssi" (int dBm, only while connected over Wi-Fi: a device on the cable has none),
    "uptime" (int seconds since the device started), "temperature" (float °C, one decimal:
    the device's own temperature, the highest of its channels), "overtemp" (True, only
    when the device reports an overtemperature) and "battery" (int percent).
    Gen2+: sys.uptime, wifi.rssi, temperature.tC and errors "overtemp" of the components
    in INTERNAL_TEMPERATURE_COMPONENTS, devicepower battery.percent. Gen1: uptime,
    wifi_sta.rssi, temperature and overtemperature (the device's own; tmp of a sensor
    device measures the surroundings and is left out), bat.value. Errors are raised as
    usual; the answer is neither kept nor logged."""
    if gen >= 2:
        status = await _rpc(session, origin, "Shelly.GetStatus", auth=auth)
        sys_status = status.get("sys")
        uptime = sys_status.get("uptime") if isinstance(sys_status, dict) else None
        wifi = status.get("wifi")
        health = _gen2_health(status)
    else:
        status = await _device_json(session, origin, "/status", auth)
        uptime, wifi = status.get("uptime"), status.get("wifi_sta")
        health = _gen1_health(status)
    seconds = _number(uptime, 0, 2**40 - 1)
    if seconds is not None:
        health["uptime"] = int(seconds)
    rssi = _rssi(wifi)
    if rssi is not None:
        health["rssi"] = rssi
    return health


async def link_status(
    session: aiohttp.ClientSession, gen: int, origin: str, auth: DeviceAuth | None = None
) -> dict[str, int | bool | None]:
    """Running time, Wi-Fi signal and pending restart in one request, read during an
    installation: {"uptime": seconds since the device started, "rssi": dBm,
    "restart_required": the device waits for a restart to apply a changed setting};
    a value is None if the device reports none (e.g. no signal on the cable; Gen1 never
    reports a pending restart). Gen2+ Shelly.GetStatus (sys.uptime, wifi.rssi,
    sys.restart_required – only a plain true or false counts), Gen1 /status (uptime,
    wifi_sta.rssi). Errors are raised as usual."""
    restart_required: bool | None = None
    if gen >= 2:
        status = await _rpc(session, origin, "Shelly.GetStatus", auth=auth)
        sys_status = status.get("sys")
        uptime = sys_status.get("uptime") if isinstance(sys_status, dict) else None
        required = sys_status.get("restart_required") if isinstance(sys_status, dict) else None
        restart_required = required if isinstance(required, bool) else None
        wifi = status.get("wifi")
    else:
        status = await _device_json(session, origin, "/status", auth)
        uptime, wifi = status.get("uptime"), status.get("wifi_sta")
    if isinstance(uptime, bool) or not isinstance(uptime, (int, float)) or not 0 <= uptime < 2**40:
        uptime = None  # also NaN and infinity (JSON allows them)
    return {
        "uptime": int(uptime) if uptime is not None else None,
        "rssi": _rssi(wifi),
        "restart_required": restart_required,
    }


NSTEPS_TIMEOUT_S = 5  # reading the update steps of a device: optional, so a short limit
NSTEPS_MAX = 9  # highest plausible number of update steps (a larger value is ignored)


async def update_nsteps(
    session: aiohttp.ClientSession, origin: str, version: str, auth: DeviceAuth | None = None
) -> int | None:
    """Gen2+: the number of update steps the device itself reports for version, or None.

    Reads Sys.GetStatus available_updates: the entry of the channel ("stable" or "beta")
    whose version equals version (compared as parsed version numbers) and that carries
    nsteps. Firmware that reorganises the memory of the device installs in two passes and
    reports nsteps 1 before the first pass and 0 when the last one starts; a regular
    update has no nsteps. The value only tells an installation to wait for a second
    pass – it is never used to choose an offer.

    None when the device reports no such entry, nsteps is no plain integer from 0 to
    NSTEPS_MAX (a bool or a text is refused), or the request fails in any other way
    within NSTEPS_TIMEOUT_S. A refused or blocked sign-in (AuthError) is raised, so the
    caller sends no further signed request (no retry is made here)."""
    try:
        wanted = parse_version(version)
        async with asyncio.timeout(NSTEPS_TIMEOUT_S):
            status = await _rpc(session, origin, "Sys.GetStatus", auth=auth)
    except AuthError:
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
        return None
    updates = status.get("available_updates")
    if not isinstance(updates, dict):
        return None
    for channel in ("stable", "beta"):
        entry = updates.get(channel)
        if not isinstance(entry, dict):
            continue
        nsteps = entry.get("nsteps")  # read as it is: 0 is a valid value ("last step started")
        if isinstance(nsteps, bool) or not isinstance(nsteps, int) or not 0 <= nsteps <= NSTEPS_MAX:
            continue
        try:
            same = parse_version(entry.get("version")) == wanted
        except ShellyError:
            continue
        if same:
            return nsteps
    return None


def _positive(value: object) -> bool:
    """True if a reported period is a number above 0 (a sleeping battery device)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


async def _battery_status(session: aiohttp.ClientSession, origin: str, auth: DeviceAuth | None) -> dict[str, bool]:
    """{"battery": bool} from the Gen2+ sys status (wakeup_period, reported by battery
    devices only); {} if it could not be read – the stored value then stays; a sign-in
    block (AuthBlockedError) is raised."""
    try:
        status = await _rpc(session, origin, "Sys.GetStatus", auth=auth)
    except UnsupportedError:
        return {"battery": False}
    except AuthBlockedError:  # a blocked device gets no further request in this read
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError):
        return {}
    return {"battery": _positive(status.get("wakeup_period"))}


# Flags of the Gen2+ Bluetooth status (BLE.GetStatus "flags", firmware 2.0.0 and later)
# that mean Bluetooth is in use now; the list is absent while Bluetooth is idle
BLE_ACTIVE_FLAGS = frozenset({"scanning", "advertising", "connected"})


def _ble_active(ble: object) -> bool | None:
    """Whether Bluetooth of a Gen2+ device is in use now, from its "ble" status: True if
    its "flags" list holds one of BLE_ACTIVE_FLAGS, False if the status has no such flag
    (idle), None if the answer has no "ble" status object."""
    if not isinstance(ble, dict):
        return None
    flags = ble.get("flags")
    return isinstance(flags, list) and any(flag in BLE_ACTIVE_FLAGS for flag in flags if isinstance(flag, str))


async def _sys_and_cloud(
    session: aiohttp.ClientSession, origin: str, auth: DeviceAuth | None
) -> tuple[dict[str, bool], bool | None, bool | None]:
    """Gen2+ battery flag, cloud connection and Bluetooth activity from one
    Shelly.GetStatus, whose result holds the status of every component under its key
    ("sys", "cloud", "ble"); used by a read that wants two of them, or the Bluetooth
    activity of a Shelly that switches Bluetooth itself (AUTO).

    Returns ({"battery": bool}, connected, ble_active): battery from sys.wakeup_period
    as in _battery_status, connected from cloud.connected as in _cloud_connected,
    ble_active as in _ble_active. battery is left out (stored value kept) when the
    request fails in any way, unsupported included, or the answer has no "sys" object;
    connected and ble_active are None when it fails or reports no value of that kind; a
    sign-in block (AuthBlockedError) is raised. Only these values are taken: the rest of
    the answer (for example sys.available_updates, Wi-Fi addresses, Bluetooth
    addresses, other component states) is neither kept nor logged."""
    try:
        status = await _rpc(session, origin, "Shelly.GetStatus", auth=auth)
    except AuthBlockedError:  # a blocked device gets no further request in this read
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError):
        return {}, None, None
    sys_status = status.get("sys")
    battery = {"battery": _positive(sys_status.get("wakeup_period"))} if isinstance(sys_status, dict) else {}
    cloud = status.get("cloud")
    connected = cloud.get("connected") if isinstance(cloud, dict) else None
    return battery, connected if isinstance(connected, bool) else None, _ble_active(status.get("ble"))


async def _list_active(
    read: Callable[[], Awaitable[dict[str, Any]]], key: str, active: Callable[[dict[str, Any]], bool]
) -> bool | str | None:
    """True/False whether a device list has an active entry; UNSUPPORTED if the
    device lacks the endpoint; None (unknown) on any other failure – a timeout or
    an authentication error is never taken for "unsupported". A sign-in block
    (AuthBlockedError) is raised: the device gets no further request."""
    try:
        data = await read()
    except UnsupportedError:
        return UNSUPPORTED
    except AuthBlockedError:  # a blocked device gets no further request in this read
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError):
        return None
    entries = data.get(key)
    if isinstance(entries, dict):  # Gen1 /settings/actions: {name: [entries]}
        entries = [e for group in entries.values() if isinstance(group, list) for e in group]
    if not isinstance(entries, list):
        return None
    return any(isinstance(e, dict) and active(e) for e in entries)


async def read_settings(
    session: aiohttp.ClientSession,
    gen: int,
    origin: str,
    fw_type: str | None,
    auth: DeviceAuth | None = None,
    extended: bool = False,
    setting: str | None = None,
) -> dict[str, Any]:
    """Shelly name, NTP server, eco mode, AP, Bluetooth, cloud and websocket debug
    switch, battery flag and power-on action of all outputs – one request (Gen2+
    Shelly.GetConfig, Gen1 /settings).

    cloud_connected: whether the device is connected to the Shelly cloud while the
    cloud is on (Gen2+ one more request, Cloud.GetStatus – when extended and the sys
    status is read too, both come from one Shelly.GetStatus; None if unknown or off).
    ble_proxy: Gen2+ with Bluetooth on or AUTO – whether Home Assistant's Bluetooth
    proxy script runs (one more request, Script.List; None if unknown).
    ble_active: Gen2+ with Bluetooth AUTO – whether Bluetooth was in use at the read
    (status flags, see _ble_active); read with Shelly.GetStatus when extended or while
    the cloud is on, else left out (stored value kept); None when Bluetooth is not AUTO.

    battery is True for a battery device that sleeps between wake-ups (Gen2+
    wakeup_period > 0 in the sys status – read only when extended, with Sys.GetStatus
    or, while the cloud is on, Shelly.GetStatus – or in the sys config; Gen1
    sleep_mode.period > 0) – such a device answers only while it is awake, so it is
    only ever detected from the device itself. Gen2+ leaves battery out (stored value
    kept) when it could not be read.

    Switch values are True/False or UNSUPPORTED; Bluetooth may also be AUTO (see
    _ble_state). extended=True (checks, Reload Device
    Info and the read after a restore) also reads whether actions/webhooks and
    schedules are active: Gen2+ needs Webhook.List and Schedule.List (no batch RPC
    exists), Gen1 needs /settings/actions; schedules of Gen1 are part of /settings.
    Only the boolean "has an active entry" is kept – never URLs, calls or scripts.

    setting (the dialog of one setting, never with extended; None: everything) saves a
    Gen2+ device the requests of the other settings: the cloud and the component status
    are read only for "cloud" and – with Bluetooth AUTO – "ble", the script list only for
    "ble". A value not read is left out (cloud_connected, ble_proxy, ble_active), unless
    the configuration alone decides it (cloud or Bluetooth off).

    A failed optional request leaves its value unknown, but a sign-in block
    (AuthBlockedError) ends the read at once: the device gets no further request."""
    outputs: list[dict[str, Any]] = []
    extra: dict[str, Any] = {}
    if gen >= 2:
        config = await _rpc(session, origin, "Shelly.GetConfig", auth=auth)
        system = config.get("sys") or {}
        name = (system.get("device") or {}).get("name")
        ntp = (system.get("sntp") or {}).get("server")
        eco = (system.get("device") or {}).get("eco_mode")
        access_point = (config.get("wifi") or {}).get("ap") or {}
        extra["ap"] = _flag(access_point.get("enable"))
        extra["ap_config"] = _ap_config(access_point)
        extra["ble"] = _ble_state(config.get("ble"))
        extra["debug_ws"] = _flag(((system.get("debug") or {}).get("websocket") or {}).get("enable"))
        extra["cloud"] = _flag((config.get("cloud") or {}).get("enable"))
        # The sys status is read only when extended and the sys config gives no wakeup_period.
        sys_wanted = extended and not _positive(system.get("wakeup_period"))
        # Bluetooth switched by the Shelly itself: whether it is in use now comes from the
        # status of all components, read only together with the sys or the cloud status and
        # for a dialog that shows one of the two (setting)
        ble_auto = extra["ble"] == AUTO and (sys_wanted or extra["cloud"] is True) and setting in (None, "cloud", "ble")
        if extra["ble"] != AUTO:
            extra["ble_active"] = None
        if (extra["cloud"] is True and sys_wanted) or ble_auto:
            # One Shelly.GetStatus instead of Cloud.GetStatus and Sys.GetStatus; after a
            # failure no second request (battery and Bluetooth activity then stay as stored).
            battery, connected, active = await _sys_and_cloud(session, origin, auth)
            extra["cloud_connected"] = connected if extra["cloud"] is True else None
            if not sys_wanted:
                battery = {}
            if ble_auto and active is not None:
                extra["ble_active"] = active
            sys_wanted = False
        else:
            battery = {}
            if extra["cloud"] is not True:
                extra["cloud_connected"] = None
            elif setting in (None, "cloud"):
                extra["cloud_connected"] = await _cloud_connected(session, origin, auth)
        # The proxy script needs Bluetooth: read while it is on or switched by the Shelly itself
        if extra["ble"] not in (True, AUTO):
            extra["ble_proxy"] = False
        elif setting in (None, "ble"):
            extra["ble_proxy"] = await _ble_proxy(session, origin, auth)
        if _positive(system.get("wakeup_period")):
            extra["battery"] = True
        if extended:
            if sys_wanted:
                battery = await _battery_status(session, origin, auth)
            extra.update(battery)
            extra["actions"] = await _list_active(
                lambda: _rpc(session, origin, "Webhook.List", auth=auth), "hooks", lambda e: e.get("enable") is True
            )
            extra["schedules"] = await _list_active(
                lambda: _rpc(session, origin, "Schedule.List", auth=auth), "jobs", lambda e: e.get("enable") is True
            )
        for key, comp in config.items():
            kind, _, index = key.partition(":")
            if (
                kind in GEN2_OUTPUTS
                and index.isdigit()
                and isinstance(comp, dict)
                and "initial_state" in comp
            ):
                outputs.append(_output(key, comp.get("name"), comp["initial_state"], GEN2_OUTPUTS[kind][1]))
        outputs.sort(key=lambda o: (o["key"].split(":")[0], int(o["key"].split(":")[1])))
    else:
        settings = await _device_json(session, origin, "/settings", auth)
        name = settings.get("name")
        ntp = (settings.get("sntp") or {}).get("server")
        eco = settings.get("eco_mode_enabled")  # not in the official Gen1 docs, reported by /settings
        # Read-only on Gen1: enabling the AP disables the station mode (official
        # docs), the device would leave the network – see GEN1_AP_NOTE.
        extra["ap"] = _flag((settings.get("wifi_ap") or {}).get("enabled"))
        extra["ap_config"] = None  # no access point form on Gen1
        extra["ble"] = UNSUPPORTED  # Gen1 devices have no Bluetooth switch
        extra["debug_ws"] = UNSUPPORTED  # Gen1 devices have no websocket debug log
        cloud = settings.get("cloud") or {}
        extra["cloud"] = _flag(cloud.get("enabled") if isinstance(cloud, dict) else None)
        connected = cloud.get("connected") if isinstance(cloud, dict) and extra["cloud"] is True else None
        extra["cloud_connected"] = connected if isinstance(connected, bool) else None
        extra["ble_proxy"] = False
        extra["battery"] = _positive((settings.get("sleep_mode") or {}).get("period"))
        # Gen1 device ID (also its mDNS host name), e.g. shelly1-B929CC
        extra["gen1_hostname"] = clip((settings.get("device") or {}).get("hostname"), 64) or None
        if extended:
            channels = [
                c for c in (settings.get("relays") or []) + (settings.get("lights") or []) if isinstance(c, dict)
            ]
            if any("schedule" in c for c in channels):
                extra["schedules"] = any(c.get("schedule") is True and c.get("schedule_rules") for c in channels)
            else:
                extra["schedules"] = UNSUPPORTED
            extra["actions"] = await _list_active(
                lambda: _device_json(session, origin, "/settings/actions", auth),
                "actions",
                lambda e: e.get("enabled") is True and bool(e.get("urls")),
            )
        mode = settings.get("mode")
        if mode != "roller":  # roller mode: relays drive a cover, no power-on action
            for i, relay in enumerate(settings.get("relays") or []):
                if isinstance(relay, dict) and "default_state" in relay:
                    states = GEN1_STATES + (("switch",) if "btn_type" in relay else ())
                    outputs.append(_output(f"relay:{i}", relay.get("name"), relay["default_state"], states))
        # RGBW2/Bulb use /settings/color|white/<i> by mode, all others /settings/light/<i>
        light_only = str(fw_type).startswith(GEN1_LIGHT_ONLY)
        kind = mode if mode in ("color", "white") and not light_only else "light"
        dimmer = str(fw_type).startswith("SHDM")  # Shelly Dimmer 1/2 also support "switch"
        for i, light in enumerate(settings.get("lights") or []):
            if isinstance(light, dict) and "default_state" in light:
                states = GEN1_STATES + (("switch",) if dimmer else ())
                outputs.append(_output(f"{kind}:{i}", light.get("name"), light["default_state"], states))
    return {
        "shelly_name": clip(name, 64) or None,
        "ntp": clip(ntp, 260) or None,
        "eco": _flag(eco),
        "outputs": outputs,
        **extra,
    }


def validate_settings(changes: dict[str, Any], outputs: list[dict[str, Any]]) -> dict[str, Any]:
    """Checks requested changes; returns them cleaned or raises ValueError."""
    clean: dict[str, Any] = {}
    if "name" in changes:
        name = changes["name"]
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ValueError("Invalid name (max. 64 printable characters)")
        clean["name"] = name.strip()
    if "ntp" in changes:
        ntp = changes["ntp"]
        if not isinstance(ntp, str) or not NTP_RE.fullmatch(ntp.strip()):
            raise ValueError("Invalid NTP server (host name or IP address, optional :port)")
        clean["ntp"] = ntp.strip()
    for key, label in (
        ("eco", "eco mode"),
        ("ap", "access point"),
        ("ble", "Bluetooth"),
        ("debug_ws", "websocket debug log"),
        ("cloud", "cloud"),
    ):
        if key in changes:
            if not isinstance(changes[key], bool):
                raise ValueError(f"Invalid {label} (true or false)")
            clean[key] = changes[key]
    if "ap_config" in changes:
        if "ap" in changes:
            raise ValueError("Access point switch and settings at once")
        clean["ap_config"] = _valid_ap_config(changes["ap_config"])
    if "aop" in changes:
        known = {o["key"]: o["options"] for o in outputs}
        aop = changes["aop"]
        if not isinstance(aop, dict) or not aop:
            raise ValueError("No power-on action given")
        for key, value in aop.items():
            if value not in known.get(key, ()):
                raise ValueError(f"Invalid power-on action for {clip(key, 32)}")
        clean["aop"] = dict(aop)
    if not clean:
        raise ValueError("Nothing to change")
    return clean


def answer_missing(err: BaseException, gen: int) -> bool:
    """Whether a settings write that failed with err (write_settings) may have reached the
    device all the same, because only its answer is missing: no answer in time, a connection
    lost on the way, an answer that cannot be read. False for a refusal of the device and for a
    connection that was never made. Exception Gen1: aiohttp repeats a GET whose kept-alive
    connection the device closed, so a connection that fails there does not tell that the
    first one did not carry the request."""
    if isinstance(err, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)):
        return gen < 2
    return isinstance(err, (TimeoutError, aiohttp.ClientError, UnreadableAnswerError))


async def write_settings(
    session: aiohttp.ClientSession, gen: int, origin: str, changes: dict[str, Any], auth: DeviceAuth | None = None
) -> bool:
    """Sends validated changes to the device. Returns True if it requests a restart."""
    restart = False
    if gen >= 2:
        system: dict[str, Any] = {}
        device = {k: changes[c] for c, k in (("name", "name"), ("eco", "eco_mode")) if c in changes}
        if device:
            system["device"] = device
        if "ntp" in changes:
            system["sntp"] = {"server": changes["ntp"]}
        if "debug_ws" in changes:  # only debug.websocket.enable – other debug outputs stay
            system["debug"] = {"websocket": {"enable": changes["debug_ws"]}}
        if system:
            result = await _rpc(session, origin, "Sys.SetConfig", {"config": system}, auth)
            restart |= bool(result.get("restart_required"))
        if "ap" in changes:  # only ap.enable – the device keeps all other Wi-Fi settings
            result = await _rpc(session, origin, "Wifi.SetConfig", {"config": {"ap": {"enable": changes["ap"]}}}, auth)
            restart |= bool(result.get("restart_required"))
        if "ap_config" in changes:  # the access point form; the client mode stays as it is
            payload = {"config": {"ap": _ap_payload(changes["ap_config"])}}
            result = await _rpc(session, origin, "Wifi.SetConfig", payload, auth)
            restart |= bool(result.get("restart_required"))
        if "ble" in changes:  # global switch below 2.0.0 only (callers refuse UNSUPPORTED and AUTO)
            result = await _rpc(session, origin, "BLE.SetConfig", {"config": {"enable": changes["ble"]}}, auth)
            restart |= bool(result.get("restart_required"))
        if "cloud" in changes:  # only cloud.enable – the server address stays
            result = await _rpc(session, origin, "Cloud.SetConfig", {"config": {"enable": changes["cloud"]}}, auth)
            restart |= bool(result.get("restart_required"))
        for key, value in changes.get("aop", {}).items():
            kind, _, index = key.partition(":")
            output = {"id": int(index), "config": {"initial_state": value}}
            result = await _rpc(session, origin, f"{GEN2_OUTPUTS[kind][0]}.SetConfig", output, auth)
            restart |= bool(result.get("restart_required"))
        return restart

    # Gen1: settings are changed via GET with query parameters
    if "ap" in changes or "ap_config" in changes:
        raise ValueError(GEN1_AP_NOTE)
    if "ble" in changes:
        raise ValueError("Gen1 devices have no Bluetooth switch")
    if "debug_ws" in changes:
        raise ValueError(GEN1_DEBUG_WS_NOTE)
    query: dict[str, str] = {}
    if "name" in changes:
        query["name"] = changes["name"]
    if "ntp" in changes:
        query["sntp_server"] = changes["ntp"]
    if "eco" in changes:
        query["eco_mode_enabled"] = "true" if changes["eco"] else "false"
    if query:
        await _device_json(session, origin, "/settings", auth, query)
    if "cloud" in changes:
        await _device_json(session, origin, "/settings/cloud", auth, {"enabled": "1" if changes["cloud"] else "0"})
    for key, value in changes.get("aop", {}).items():
        kind, _, index = key.partition(":")
        if kind not in GEN1_OUTPUT_KINDS or not index.isdigit():
            raise ValueError(f"Unknown output {clip(key, 32)}")
        await _device_json(session, origin, f"/settings/{kind}/{int(index)}", auth, {"default_state": value})
    return restart


GEN1_AP_NOTE = (
    "Not available on Gen1: enabling the access point turns off the Wi-Fi client mode, "
    "the device would leave your network"
)
GEN1_DEBUG_WS_NOTE = "Gen1 devices have no websocket debug log"


@dataclass(frozen=True, slots=True)
class Protection:
    """Password protection of a device as its /shelly answer reports it.

    enabled: True/False, None if the device does not report it. device_id: the Gen2+
    device ID (None for Gen1 or when the answer has none); it is the realm a new
    password is set with (Shelly.SetAuth accepts only the device ID). auth_domain:
    the Gen2+ realm the device's current password is bound to (Shelly.GetDeviceInfo,
    null without a password) exactly as the device sent it – never shortened, checked
    by realm before it is used. It normally equals device_id; firmware 2.2.0 renamed
    the ID of the 1PM Mini Gen3/Gen4, and a password set during that time stays bound
    to the 2.2.0 ID after 2.2.1 restored the former one. gen and mac: the generation
    and MAC address the answer reports (None when not known), compared with the known
    device before anything else is sent to it."""

    enabled: bool | None
    device_id: str | None = None
    auth_domain: str | None = None
    gen: int | None = None
    mac: str | None = None

    @property
    def realm(self) -> str | None:
        """Realm the device's current password is bound to: auth_domain while the
        protection is on, if it is 1-64 letters, digits or hyphens and differs from
        device_id only before the last hyphen (the same MAC suffix, as the 2.2.0
        rename keeps it); otherwise device_id. A realm the device does not challenge
        with is still refused by DeviceAuth."""
        domain, device_id = self.auth_domain, self.device_id
        if self.enabled is not True or not domain or not device_id or not AUTH_DOMAIN_RE.fullmatch(domain):
            return device_id
        prefix, _, suffix = domain.rpartition("-")
        id_prefix, _, id_suffix = device_id.rpartition("-")
        # rpartition gives an empty prefix without a hyphen: both need a name and a suffix
        return domain if prefix and id_prefix and suffix and suffix == id_suffix else device_id

    def same_device(self, known_id: str | None, mac: object = None) -> bool:
        """True if device_id belongs to the device known by known_id or mac: its
        suffix after the last hyphen (the MAC address in lower case, which the 2.2.0
        rename keeps) equals that of known_id or the hex digits of mac, ignoring
        case. Also True when neither is known (nothing to compare with); False
        without a device_id."""
        if not self.device_id:
            return False
        suffix = self.device_id.rpartition("-")[2].lower()
        known = {
            value
            for value in (
                (known_id or "").rpartition("-")[2].lower(),
                re.sub(r"[^0-9a-f]", "", str(mac or "").lower()),
            )
            if value
        }
        return not known or (bool(suffix) and suffix in known)


async def protection_status(session: aiohttp.ClientSession, origin: str) -> Protection:
    """Password protection as reported by /shelly (no authentication needed), with
    the Gen2+ device ID and auth domain of the same answer (see Protection). An empty
    device ID becomes None, so it never replaces a known one; so does an empty MAC
    address (its generation and MAC address, see Protection)."""
    info = await _device_json(session, origin, "/shelly")
    gen = int_field(info, "gen", 1)
    value = info.get("auth_en" if gen >= 2 else "auth")
    enabled = value if isinstance(value, bool) else None
    mac = plain(info.get("mac"), 32).upper() or None
    if gen < 2:
        return Protection(enabled, gen=gen, mac=mac)
    domain = info.get("auth_domain")
    return Protection(
        enabled,
        clip(info.get("id"), 64) or None,
        domain if isinstance(domain, str) else None,
        gen,
        mac,
    )


async def set_protection(
    session: aiohttp.ClientSession,
    gen: int,
    origin: str,
    realm: str | None,
    new_auth: DeviceAuth | None,
    auth: DeviceAuth | None = None,
) -> None:
    """Enable/change (new_auth = DeviceAuth of the new password) or disable
    (new_auth None) the device's password protection.

    Gen2+: Shelly.SetAuth with user admin, the realm and the HA1 (null disables).
    The realm must be the device ID, never its auth domain: Shelly.SetAuth accepts
    only the device ID, and new_auth.ha1 must be derived from the same realm. Gen1:
    /settings/login with the user name of new_auth (default admin); an answer that
    reports another user name raises ShellyError naming it (the device may now be
    protected under a name this app does not know). The caller must verify the result
    – a lost or ambiguous answer proves nothing. Network errors are re-raised without
    any URL (Gen1 carries the password in the query)."""
    try:
        if gen >= 2:
            if not realm:
                raise ShellyError("Device ID unknown – run a check first")
            params = {"user": AUTH_USER, "realm": realm, "ha1": new_auth.ha1 if new_auth else None}
            await _rpc(session, origin, "Shelly.SetAuth", params, auth)
        elif new_auth:
            login = {"enabled": "1", "username": new_auth.user, "password": new_auth.password or ""}
            answer = await _device_json(session, origin, "/settings/login", auth, login)
            reported = answer.get("username")
            if isinstance(reported, str) and reported != new_auth.user:
                raise ShellyError(f"The Shelly reports the user name “{plain(reported, 50)}” instead of the one sent")
        else:
            await _device_json(session, origin, "/settings/login", auth, {"enabled": "0"})
    except aiohttp.ClientError as err:
        raise ShellyError(f"Device not reachable ({type(err).__name__})") from None


async def restart(session: aiohttp.ClientSession, gen: int, origin: str, auth: DeviceAuth | None = None) -> None:
    """Restarts the device (Gen2+ Shelly.Reboot, Gen1 /reboot)."""
    if gen >= 2:
        await _rpc(session, origin, "Shelly.Reboot", auth=auth)
    else:
        await _device_json(session, origin, "/reboot", auth)


# ------------------------------------------------------------------------ HTTPS certificate of the device

# Longest piece of a PEM text in one Shelly.PutHTTPServerCert / Shelly.PutHTTPServerKey call
# (the device appends the following pieces, "append": true)
PUT_CHUNK = 1024


async def _put_pem(
    session: aiohttp.ClientSession, origin: str, method: str, pem: str, auth: DeviceAuth | None, once: bool = False
) -> dict[str, Any]:
    """Send a PEM text with method (Shelly.PutHTTPServerCert or Shelly.PutHTTPServerKey) in
    pieces of at most PUT_CHUNK characters, the first with "append": false, every further
    one with "append": true. Returns the answer to the last piece ({"len", "restart_required"}).

    once: every piece goes out exactly one time (see _call). With credentials each piece is
    signed from the start with the challenge of a _challenge request sent right before it
    (None: the device does not ask for a password, the piece goes out unsigned); a 401 to
    the piece raises AuthError and the piece is not sent again."""
    answer: dict[str, Any] = {}
    for start in range(0, len(pem), PUT_CHUNK):
        params = {"data": pem[start : start + PUT_CHUNK], "append": start > 0}
        presigned = await _challenge(session, origin) if once and auth is not None else None
        answer = await _rpc(session, origin, method, params, auth, once=once, presigned=presigned)
    return answer


async def put_server_certificate(
    session: aiohttp.ClientSession, origin: str, cert_pem: str, auth: DeviceAuth | None
) -> None:
    """Gen2+ firmware 2.0+: store a certificate as the device's HTTPS server certificate
    (Shelly.PutHTTPServerCert in pieces, see _put_pem; its key follows with put_server_key).
    A refusal of the device is raised (DeviceError; UnsupportedError for firmware without
    the method)."""
    await _put_pem(session, origin, "Shelly.PutHTTPServerCert", cert_pem, auth)


async def put_server_key(session: aiohttp.ClientSession, origin: str, key_pem: str, auth: DeviceAuth | None) -> bool:
    """Gen2+ firmware 2.0+: store the private key of the certificate sent with
    put_server_certificate (Shelly.PutHTTPServerKey in pieces, see _put_pem). True if the
    last answer says restart_required: the device has a certificate and a matching key now
    and uses them after its next restart. Over plain HTTP every piece of the key travels
    exactly once (_put_pem with once: signed from the start with a fresh challenge when
    credentials are stored, never repeated after a 401 or 429); over the pinned https origin
    the usual requests apply. A refusal of the device is raised (DeviceError, RejectedError,
    AuthError; UnsupportedError for firmware without the method); the key never appears in
    an error raised here (only the device's own answer does)."""
    once = URL(origin).scheme != "https"
    answer = await _put_pem(session, origin, "Shelly.PutHTTPServerKey", key_pem, auth, once)
    return answer.get("restart_required") is True


async def remove_server_certificate(session: aiohttp.ClientSession, origin: str, auth: DeviceAuth | None) -> bool:
    """Gen2+ firmware 2.0+: remove the device's own HTTPS server certificate
    (Shelly.PutHTTPServerCert with "data": null; the device drops certificate, key and CA
    bundle and, after its next restart, presents its factory certificate again or switches
    HTTPS off). True if the answer says restart_required."""
    answer = await _rpc(session, origin, "Shelly.PutHTTPServerCert", {"data": None}, auth)
    return answer.get("restart_required") is True


# ------------------------------------------------------------------------ Diagnosis of the connections

FETCH_TEST_TIMEOUT_S = 8  # seconds the device waits for the download server (HTTP.GET timeout)

PORT_TIMEOUT_S = 5  # seconds for opening the TCP connection to a device


async def fetch_test(
    session: aiohttp.ClientSession, origin: str, url: str, auth: DeviceAuth | None = None
) -> dict[str, Any]:
    """Gen2+: let the device fetch url itself (HTTP.GET) and return its answer
    {"code": HTTP status, "message": text}. The body is not taken over. A request the
    device could not make (timeout, no connection, refused) is a ShellyError with the
    device's message and code, e.g. "Deadline Exceeded (code -104)"."""
    answer = await _rpc(session, origin, "HTTP.GET", {"url": url, "timeout": FETCH_TEST_TIMEOUT_S}, auth)
    code = answer.get("code")
    return {
        "code": code if isinstance(code, int) and not isinstance(code, bool) else None,
        "message": clip(answer.get("message"), 80),
    }


# Error code of a device answer at the end of its text (device_error): "… (code -114)"
_FETCH_CODE_RE = re.compile(r"\(code (-?\d+)\)$")
# Low-level code at the end of the device's message, e.g. "-1: Connection error: -14"
_FETCH_DETAIL_RE = re.compile(r"error:\s*(-\d+)")


def fetch_error(text: str, url: str) -> str:
    """Readable text of a failed fetch of the connection test (fetch_test): the codes of
    the device's answer instead of its message, e.g. "No connection to <url>:
    connection error (Shelly code -114 / -14)". Texts without a device code (password,
    unsupported …) stay as they are; the raw text is kept by the caller for the log."""
    match = _FETCH_CODE_RE.search(text)
    if not match:
        return text
    code = match.group(1)
    detail = _FETCH_DETAIL_RE.search(text)
    codes = f"{code} / {detail.group(1)}" if detail and detail.group(1) != code else code
    if code == "-104":
        return f"No connection to {url}: timeout after {FETCH_TEST_TIMEOUT_S} s (Shelly code {codes})"
    if code == "-114":
        return f"No connection to {url}: connection error (Shelly code {codes})"
    return f"The device could not fetch {url} (Shelly code {codes})"


# Prefix of a refusal the device sent as an RPC error (_rpc)
_DEVICE_REPORTS = "Device reports: "
# Error code of a device answer (device_error) at its end: "Invalid argument (code -103)"
# with a message, the bare "code -103" without one
_AP_CODE_RE = re.compile(r"(?:\(code (-?\d+)\)|^code (-?\d+))$")


def ap_refusal(text: str, open_requested: bool, had_password: bool) -> str:
    """Readable text of an access point form (Wifi.SetConfig) the Shelly refused.

    text is the text of the refusal ("Device reports: <device answer>"); open_requested
    is True for an open access point, had_password True if the device reported its
    access point with a password before the change. Secure provisioning (Shelly API docs,
    firmware 1.7.5 and newer) keeps an access point password once one was set, and the
    docs name no error code for it: so every coded refusal of an open access point that
    had a password gets that reason. Another refusal with code -103 (INVALID ARGUMENT)
    names the settings as invalid. Both keep the device's answer in brackets; any other
    text (no device answer, no code, another code) stays as it is."""
    answer = text.removeprefix(_DEVICE_REPORTS)
    match = _AP_CODE_RE.search(answer) if answer != text else None
    if not match:
        return text
    if open_requested and had_password:
        return (
            "An open access point is no longer possible on this Shelly once a password was set – use a password"
            f" instead (device answer: {answer})"
        )
    if (match.group(1) or match.group(2)) == "-103":
        return f"The Shelly refused these access point settings as invalid (device answer: {answer})"
    return text


async def port_open(ip: str, port: int) -> float:
    """Seconds needed to open a TCP connection to ip:port (closed at once, nothing is
    sent). TimeoutError or OSError if the device does not accept it within
    PORT_TIMEOUT_S."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    _reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), PORT_TIMEOUT_S)
    elapsed = loop.time() - started
    writer.close()
    with contextlib.suppress(OSError):  # the device closed first: the connection was made all the same
        await writer.wait_closed()
    return elapsed


async def answers(session: aiohttp.ClientSession, origin: str, pin: bytes | None = None) -> float:
    """Seconds until the device answered GET /shelly (no authentication needed);
    ShellyError if the answer is no device information. pin: the SHA-256 of the
    certificate an https origin must present, instead of the pin registered for the
    origin (a pinned device asked at a new address; CertificateChangedError for another
    certificate)."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    if pin is None:
        status, data = await _call(session, origin, "/shelly", None)
    else:
        try:
            status, data = await _exchange(session, URL(origin + "/shelly"), None, None, FingerprintSet([pin]))
        except aiohttp.ServerFingerprintMismatch as err:
            raise _certificate_changed(err) from None
    if status >= 400 or not isinstance(data, dict):
        raise ShellyError(f"No device information (HTTP {status})")
    return loop.time() - started


async def plain_http_mac(session: aiohttp.ClientSession, ip: str, port: int = 80) -> str:
    """MAC address (upper case) the device at 'http://<ip>:<port>' reports on GET /shelly
    over plain HTTP – the evidence that a pinned device switched HTTPS off. Never with
    credentials (a password challenge raises AuthError), redirects are not followed
    (HttpsRequiredError for one to HTTPS); only an HTTP 200 answer with a MAC address
    counts, anything else raises ShellyError. ip comes from a validated device origin."""
    host = f"[{ip}]" if ":" in ip else ip
    status, data = await _call(session, f"http://{host}:{port}", "/shelly", None)
    mac = data.get("mac") if isinstance(data, dict) else None
    if status != 200 or not isinstance(mac, str) or not mac:
        raise ShellyError(f"No device information (HTTP {status})")
    return clip(mac, 32).upper()
