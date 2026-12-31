"""Manager, layer 1 of 9: state, persistence, Home Assistant access, app options and the
check slot.

The manager is one object built from layers, each in its own module and each extending
the one before: ManagerCore (this file) -> FirmwareStore (manager_store) ->
Transfers (manager_transfer) -> DeviceSettings (manager_devices) -> Backups
(manager_backups) -> Checks (manager_checks) -> Installs (manager_installs) -> Schedules
(manager_schedules) -> Manager (manager). A layer only uses what the layers below it
provide; the complete object is manager.Manager.

State lives in /data/state.json (with the previous save as backup state.bak, see
ManagerCore.save and _load), firmware in /data/firmware, device passwords in
/data/credentials.json, changelogs in /data/changelog.json, the activity log in
/data/events.json and the backups of device settings in /data/backups (all private to
the app, paths in data_paths).
The full check ("check all") runs exclusively (asyncio.Lock): it starts only while no
single-device check, installation or Reload Device Info runs, and blocks all of them
while it runs. Single-device checks and installations of different devices run in
parallel; one device is checked, installed or reloaded at most once at a time. Every
check is reserved synchronously before it starts (reserve_check).

Progress is kept in memory only (self.progress of the full check, self.activity per
device): the UI shows it while polling, nothing of it is persisted.
"""

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import re
import secrets
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, TypeGuard, cast
from urllib.parse import urlsplit

import aiohttp
import app_options
import data_paths
import device_tls
import schedule
import timetable
from backup_store import BackupStore, normalize_mac
from changelog import Changelogs, checked_version
from credentials import BackupKeys, Credentials, DefaultConfigPasswords
from events import EventLog
from shelly import (
    ANOTHER_SHELLY,
    AuthError,
    CertificateChangedError,
    CertificateUntrustedError,
    DeviceAuth,
    HttpsGoneError,
    HttpsRequiredError,
    OtherDeviceError,
    ShellyError,
    clip,
    error_text,
    parse_json,
    plain,
    port_open,
    same_secret,
    usable_time,
)
from shelly_net import HTTPS_PORT, lan_origin, origin_ip, resolve_lan_address
from tls import CertificatePins, format_fingerprint

log = logging.getLogger("sfm.manager")

# A device entry of state.json and a store entry of the firmware store: plain JSON
# objects whose fields are listed in docs/codemap/data.md.
Device = dict[str, Any]

FirmwareMeta = dict[str, Any]

# Key of a provide task (Checks._shared_provide): firmware ID, version, SHA-256 of the offered
# file (from its URL; the URL itself when it names none)
ProvideKey = tuple[str, str, str]

# Device status – shown like this in the UI
STATUS_CURRENT = "up-to-date"

STATUS_AVAILABLE = "available"  # newer version known, provided at the next check (after a downgrade)

STATUS_READY = "ready"  # firmware downloaded, waiting for manual installation

STATUS_INSTALLING = "installing"

STATUS_UNCLEAR = "unconfirmed"  # installation without confirmed target version

STATUS_ERROR = "error"

# A battery device (marker battery, detected from the device while awake) that was
# not reachable: it sleeps between wake-ups, so this is no error
STATUS_ASLEEP = "asleep"

# Gen1 device while Gen1 updates are disabled; also a Gen2+ device whose beta offer was
# withdrawn at the start because beta firmware is switched off (until its next check)
STATUS_SKIPPED = "skipped"

PENDING = (STATUS_READY, STATUS_INSTALLING)  # device holds a firmware file

# Device list sections for the UI (see section_of), in the order they are shown; the
# read-only list of other Shellys (Manager.others) follows them
SECTION_UPDATES = "updates"
# Confirmed installations (also beta versions) until the next check of the device; shown
# between the stable updates and the beta updates
SECTION_UPDATED = "updated"
SECTION_BETA = "beta"  # provided beta versions: own section after the stable updates
SECTION_ATTENTION = "attention"
SECTION_NOT_CHECKED = "not_checked"
SECTION_UP_TO_DATE = "up_to_date"
SECTION_ASLEEP = "asleep"
SECTION_IGNORED = "ignored"
SECTION_REMOVED = "removed"

# Where the marker battery (sleeping battery device) comes from (device field battery_source)
BATTERY_FROM_DEVICE = "device"  # reported by the device itself while awake (always wins)

BATTERY_FROM_HA = "home_assistant"  # Shelly battery sensor in Home Assistant, device never reported it

# Certificate state of a device reached over HTTPS (cert_state; None for an http origin)
CERT_STATE_TRUSTED = "trusted"  # its certificate is pinned and no other one was presented since
CERT_STATE_UNTRUSTED = "untrusted"  # https origin without a pin: nothing is sent to it
CERT_STATE_CHANGED = "changed"  # it presented another certificate than the pinned one
# A device at its https origin (pinned or not) refused HTTPS while the same device (MAC address)
# answered over plain HTTP at its IP (device field https_off): nothing is sent to it until the
# user switches it back to HTTP
CERT_STATE_HTTPS_OFF = "https_off"
# Refusal while the certificate of the device is being trusted (read again; trust_certificate, forget_device)
CERT_TRUSTING = "The certificate of this Shelly is being trusted – please try again in a moment"
# Errors of a device whose certificate needs the user's review (not "unreachable": it answered the handshake)
CERTIFICATE_ERRORS = (CertificateUntrustedError, CertificateChangedError)
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")  # a stored certificate fingerprint (lower-case hex)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")  # a stored date (YYYY-MM-DD)
ISSUER_MAX = 200  # characters of a stored certificate issuer
PIN_FIELDS = frozenset({"sha256", "since", "at", "issuer", "created"})  # fields a stored pin may have (valid_pin)
# Origin of a pinned certificate (pin_origin, public_state cert.origin): made by this app, a
# factory certificate of the Shelly, a certificate of another issuer
PIN_ORIGIN_APP = "app"
PIN_ORIGIN_FACTORY = "factory"
PIN_ORIGIN_OTHER = "other"
# Issuer of a factory certificate: names Allterco anywhere, or Shelly in its organization (O=); a
# certificate this app makes carries only CN "Shelly <model>" (device_cert), so it never matches
FACTORY_ISSUER_RE = re.compile(r"allterco|\bO=[^,]*shelly", re.IGNORECASE)


def is_https(origin: object) -> bool:
    """True for a device origin reached over HTTPS ('https://<ip>:443')."""
    return isinstance(origin, str) and origin.lower().startswith("https://")


def https_origin(origin: str) -> str:
    """'https://<ip>:443' for the IP of a device origin (an IPv6 address in brackets)."""
    ip = origin_ip(origin) or ""
    host = f"[{ip}]" if ":" in ip else ip
    return f"https://{host}:{HTTPS_PORT}"


def valid_pin(value: object) -> TypeGuard[dict[str, Any]]:
    """Shape of a stored certificate pin (device field tls): {"sha256": 64 hex, "since": date}
    and optionally "at" (time it was trusted, seconds; a pin stored without it ranks as 0),
    "issuer" (issuer of the pinned certificate as read then, text of at most ISSUER_MAX
    characters or None) and "created" (True only: the app made the certificate itself, see
    device_cert). A pin without them stays valid."""
    if not isinstance(value, dict) or not {"sha256", "since"} <= set(value) <= PIN_FIELDS:
        return False
    at, issuer = value.get("at", 0), value.get("issuer")
    return (
        isinstance(value["sha256"], str)
        and SHA256_HEX_RE.fullmatch(value["sha256"]) is not None
        and isinstance(value["since"], str)
        and DATE_RE.fullmatch(value["since"]) is not None
        and isinstance(at, int)
        and not isinstance(at, bool)
        and at >= 0
        and (issuer is None or (isinstance(issuer, str) and len(issuer) <= ISSUER_MAX))
        and value.get("created", True) is True
    )


def pin_origin(pin: dict[str, Any] | None) -> str | None:
    """Where a pinned certificate comes from (PIN_ORIGIN_*): made by this app (the pin's
    "created"), a factory certificate (FACTORY_ISSUER_RE: its stored issuer names Allterco,
    or Shelly as its organization, any case), another issuer, or None when the pin has no
    stored issuer or there is no pin. A certificate of this app trusted through the trust
    dialog (no "created": e.g. after a timeout of its job, or after a restore) has the issuer
    "CN=Shelly <model>" without an organization: "other", never "factory"."""
    if pin is None:
        return None
    if pin.get("created") is True:
        return PIN_ORIGIN_APP
    issuer = pin.get("issuer")
    if not isinstance(issuer, str):
        return None
    return PIN_ORIGIN_FACTORY if FACTORY_ISSUER_RE.search(issuer) else PIN_ORIGIN_OTHER


def valid_https_off(value: object) -> TypeGuard[dict[str, Any]]:
    """Shape of the device fields https_off and new_ip: {"at": seconds} (time HTTPS was found
    switched off, or time a pinned device got an IP where it has not answered over HTTPS yet)."""
    return (
        isinstance(value, dict)
        and set(value) == {"at"}
        and isinstance(value["at"], int)
        and not isinstance(value["at"], bool)
        and value["at"] >= 0
    )


def valid_https_on(value: object) -> TypeGuard[dict[str, Any]]:
    """Shape of the device field https_on: {"at": seconds, "sha256": 64 hex} (time port 443
    of a Shelly reached over http last completed a TLS handshake, and the SHA-256 of the
    certificate it presented then; see Checks._probe_https_on). Kept in state.json only."""
    return (
        isinstance(value, dict)
        and set(value) == {"at", "sha256"}
        and isinstance(value["at"], int)
        and not isinstance(value["at"], bool)
        and value["at"] >= 0
        and isinstance(value["sha256"], str)
        and SHA256_HEX_RE.fullmatch(value["sha256"]) is not None
    )


def valid_served(value: object) -> TypeGuard[dict[str, Any]]:
    """Shape of a recorded complete download (device field served_ok, state key
    last_download): {"at": seconds, "url": download base URL at that time, "port": host
    port of the download server at that time or None (not known)} and, for last_download,
    "device" (name of the Shelly); "port" may be missing (not known)."""
    if not isinstance(value, dict) or set(value) - {"device", "port"} != {"at", "url"}:
        return False
    at, url, device, port = value["at"], value["url"], value.get("device", ""), value.get("port")
    number = isinstance(at, int) and usable_time(at)
    port_ok = port is None or (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= MAX_PORT)
    return number and port_ok and isinstance(url, str) and isinstance(device, str)


def valid_seen(value: object) -> TypeGuard[dict[str, Any]]:
    """Shape of the stored certificate of the last failed attempt (device field tls_seen):
    {"sha256": 64 hex, "issuer": text or None, "not_before"/"not_after": date or None, "at": time}."""
    if not isinstance(value, dict) or set(value) != {"sha256", "issuer", "not_before", "not_after", "at"}:
        return False
    issuer = value["issuer"]
    dates = (value["not_before"], value["not_after"])
    dates_ok = all(d is None or (isinstance(d, str) and DATE_RE.fullmatch(d)) for d in dates)
    return (
        isinstance(value["sha256"], str)
        and SHA256_HEX_RE.fullmatch(value["sha256"]) is not None
        and (issuer is None or (isinstance(issuer, str) and len(issuer) <= ISSUER_MAX))
        and dates_ok
        and isinstance(value["at"], int | float)
        and not isinstance(value["at"], bool)
    )


def _generation(value: object) -> bool:
    """True for a device generation as stored: a whole number of at least 1 (not a bool)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _text(value: object) -> bool:
    """True for a text."""
    return isinstance(value, str)


# Fields of a stored device entry that the lists compare, sort or compute with, and the
# check a stored value (not None) must pass. A value of another type (a state file edited by
# hand or damaged otherwise) is dropped at the start with a warning (_check_device_fields):
# the next check of the device sets it again (the times of installations: the next installation)
DEVICE_FIELD_CHECKS: dict[str, Callable[[object], bool]] = {
    "name": _text,
    "type": _text,
    "file": _text,
    "gen": _generation,
    "last_check": usable_time,
    "last_success": usable_time,
    "last_update": usable_time,
    "installed_at": usable_time,  # time of the last confirmed installation
}

# Fields of a store entry (FirmwareMeta) that identify its firmware: a store
# entry with a value of another type is dropped at the start with a warning – its file
# stays and is read back like any file the store does not list (FirmwareStore.adopt_files)
FIRMWARE_FIELD_CHECKS: dict[str, Callable[[object], bool]] = {"gen": _generation, "type": _text, "version": _text}


def _damaged_fields(entry: dict[str, Any], checks: dict[str, Callable[[object], bool]]) -> list[str]:
    """Names of the fields of a stored entry whose value (not None) fails its check."""
    return [key for key, valid in checks.items() if entry.get(key) is not None and not valid(entry[key])]


def seen_entry(info: device_tls.CertificateInfo) -> dict[str, Any]:
    """Device field tls_seen for a certificate the device presented now."""
    issuer = clip(info.issuer, ISSUER_MAX) if info.issuer else None
    return {
        "sha256": info.sha256.hex(),
        "issuer": issuer,
        "not_before": info.not_before,
        "not_after": info.not_after,
        "at": int(time.time()),
    }


def cert_state(dev: Device) -> str | None:
    """CERT_STATE_* of a device reached over HTTPS, None for any other origin: https_off
    while HTTPS was found switched off (https_off), untrusted without a pin, changed while
    the certificate of the last failed attempt (tls_seen) differs from the pin, else
    trusted."""
    if not is_https(dev.get("origin")):
        return None
    if valid_https_off(dev.get("https_off")):
        return CERT_STATE_HTTPS_OFF
    pin = dev.get("tls")
    if not valid_pin(pin):
        return CERT_STATE_UNTRUSTED
    seen = dev.get("tls_seen")
    if valid_seen(seen) and seen["sha256"] != pin["sha256"]:
        return CERT_STATE_CHANGED
    return CERT_STATE_TRUSTED


def needs_review(dev: Device) -> bool:
    """The certificate of the device is untrusted or changed, or HTTPS is switched off on
    it: the user has to review it."""
    return cert_state(dev) in (CERT_STATE_UNTRUSTED, CERT_STATE_CHANGED, CERT_STATE_HTTPS_OFF)


def answers_other(dev: Device, gen: object, mac: object, known_mac: object = None) -> bool:
    """True if the device that answers at the address of the listed device dev is not that
    device, by the generation (gen) and MAC address (mac) it reports: its MAC address differs
    from the known one – known_mac if it is a MAC address, else ha_mac (the MAC address of the
    device registry entry, noted at the last check; never taken from a device), else the
    stored one; a reported value that is no MAC address differs as well –, or its generation
    differs from the stored one (the generation of a known device never changes). None
    known: never (nothing to compare with); a generation not reported is not compared."""
    known = normalize_mac(known_mac) or normalize_mac(dev.get("ha_mac")) or normalize_mac(dev.get("mac"))
    if known is not None and normalize_mac(mac) != known:
        return True
    stored = dev.get("gen")
    return isinstance(stored, int) and gen is not None and stored != gen


def refuse_other(dev: Device, gen: object, mac: object, known_mac: object = None) -> None:
    """Raise OtherDeviceError (ANOTHER_SHELLY) if another device answers at the address of
    the listed device dev (see answers_other); called before anything else is sent to it."""
    if answers_other(dev, gen, mac, known_mac):
        raise OtherDeviceError(ANOTHER_SHELLY)


# Fields of the shown state a check replaces with the error ANOTHER_SHELLY; the marker
# other_shelly keeps them as they were (see note_other_shelly, own_shelly_answered)
OTHER_SHELLY_KEPT = ("status", "message", "error_level", "unreachable", "device_failed")


def note_other_shelly(dev: Device) -> None:
    """A check of dev found another Shelly at its address (called before the check writes
    its error ANOTHER_SHELLY): marker other_shelly = {"at": seconds, "before": the shown state
    until then (OTHER_SHELLY_KEPT)}. A marker that is already set keeps its time and state
    (the state from before the first finding); a shown ANOTHER_SHELLY error is no state to
    go back to ("before" stays empty). Only an answer of the device itself drops the marker
    (own_shelly_answered): later results of nobody (e.g. not reachable) leave it set."""
    if isinstance(dev.get("other_shelly"), dict):
        return
    shown_other = dev.get("status") == STATUS_ERROR and dev.get("message") == ANOTHER_SHELLY
    before = {} if shown_other else {key: dev[key] for key in OTHER_SHELLY_KEPT if key in dev}
    dev["other_shelly"] = {"at": int(time.time()), "before": before}


def other_shelly_found(dev: Device) -> bool:
    """Another Shelly answered at the address of dev and the device itself has not answered
    there since (marker other_shelly, see note_other_shelly; a damaged marker counts as set).
    A device that shows the error ANOTHER_SHELLY without the marker (state saved by an
    earlier version) counts as well, until a check or Reload Device Info finds the device
    itself again (own_shelly_answered)."""
    if dev.get("other_shelly") is not None:
        return True
    return dev.get("status") == STATUS_ERROR and dev.get("message") == ANOTHER_SHELLY


def own_shelly_answered(dev: Device) -> None:
    """The device itself answered at its address (its /shelly answer matched, see
    refuse_other; called before any credentials are sent): the marker other_shelly is
    dropped. While the device still shows the error ANOTHER_SHELLY of that finding, its
    shown state from before comes back (the marker's "before"). Without a usable one (a
    marker with an empty "before", or the error saved by an earlier version without a
    marker) the error is taken off and the device shows no check result, as one never
    checked, until the next check writes its own; either way the lock of the finding
    (other_shelly_found) ends."""
    marker = dev.pop("other_shelly", None)
    if not (dev.get("status") == STATUS_ERROR and dev.get("message") == ANOTHER_SHELLY):
        return
    before = marker.get("before") if isinstance(marker, dict) else None
    for key in OTHER_SHELLY_KEPT:
        dev.pop(key, None)
    if isinstance(before, dict) and isinstance(before.get("status"), str):
        dev.update({key: value for key, value in before.items() if key in OTHER_SHELLY_KEPT})


def fingerprint(sha256_hex: str) -> str:
    """A stored SHA-256 in the notation of the UI ("AB:CD:…")."""
    return format_fingerprint(bytes.fromhex(sha256_hex))


def short_fingerprint(sha256_hex: str) -> str:
    """A SHA-256 shortened for the log: the first four and the last two bytes ("4A:9C:E1:07…0B:CE")."""
    full = fingerprint(sha256_hex)
    return f"{full[:11]}…{full[-5:]}"


def cert_view(dev: Device, seen: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Certificate of a device for the UI (public_state "cert"): None for an http origin,
    else {"state", "sha256" (pinned, "AB:CD:…") or None, "since" or None, "origin" of the
    pin (pin_origin: "app", "factory", "other" or None), "issuer" of the pin or None, "seen"
    {"sha256", "issuer", "not_before", "not_after"} or None}. seen: a certificate read now,
    shown instead of the stored one of the last failed attempt."""
    state = cert_state(dev)
    if state is None:
        return None
    pin = dev.get("tls") if valid_pin(dev.get("tls")) else None
    if seen is None:
        seen = dev.get("tls_seen") if valid_seen(dev.get("tls_seen")) else None
    return {
        "state": state,
        "sha256": fingerprint(pin["sha256"]) if pin else None,
        "since": pin["since"] if pin else None,
        "origin": pin_origin(pin),
        "issuer": pin.get("issuer") if pin else None,
        "seen": None if seen is None else {
            "sha256": fingerprint(seen["sha256"]),
            "issuer": seen["issuer"],
            "not_before": seen["not_before"],
            "not_after": seen["not_after"],
        },
    }  # fmt: skip


def section_of(dev: Device) -> str:
    """Section of the device list a device belongs to (SECTION_*): removed and ignored
    devices first by their marker; a running downgrade (marker downgrade) is no offered
    update: the device stays in the section it had before (downgrade_from); then a
    confirmed installation (marker updated, also of a beta version) in the recently
    updated section until the next check – an intermediate version (step_target) stays
    with the updates –, provided updates (also an unconfirmed or failed installation that
    stays there until the next check) – beta versions (marker beta) in their own section –
    unless the certificate of the device needs a review (needs_review: attention first), devices that need attention
    (error, unconfirmed installation, no usable address), never checked devices
    (also Gen1 devices skipped while Gen1 updates are disabled), up to date devices
    and sleeping battery devices."""
    status = dev.get("status")
    if dev.get("removed"):
        return SECTION_REMOVED
    if dev.get("ignored"):
        return SECTION_IGNORED
    if dev.get("downgrade") and status in PENDING:
        return str(dev.get("downgrade_from") or SECTION_UP_TO_DATE)
    if needs_review(dev):
        return SECTION_ATTENTION
    if dev.get("updated") and status == STATUS_CURRENT and dev.get("step_target") is None:
        return SECTION_UPDATED
    if status in (STATUS_AVAILABLE, *PENDING) or installed_recently(dev) or holds_file(dev):
        return SECTION_BETA if dev.get("beta") else SECTION_UPDATES
    if status in (STATUS_ERROR, STATUS_UNCLEAR) or dev.get("address_issue"):
        return SECTION_ATTENTION
    if status == STATUS_ASLEEP:
        return SECTION_ASLEEP
    if status == STATUS_CURRENT:
        return SECTION_UP_TO_DATE
    return SECTION_NOT_CHECKED  # skipped, unregistered (older versions) or no result


def installed_recently(dev: Device) -> bool:
    """A confirmed or unconfirmed installation the device list keeps (marker updated) until
    the next full check or a check of the device: confirmed in the recently updated card,
    unconfirmed or an intermediate version in the updates card (section_of)."""
    return bool(dev.get("updated")) and dev.get("status") in (STATUS_CURRENT, STATUS_UNCLEAR)


def has_update(dev: Device) -> bool:
    """An update is offered or provided for the device (available, ready, installing) –
    not a running downgrade, which installs an older version."""
    status = dev.get("status")
    return status in (STATUS_AVAILABLE, *PENDING) and not (dev.get("downgrade") and status in PENDING)


def shown_status(dev: Device, installing: bool) -> str | None:
    """Status the device list shows (installing: the device is in the installation queue
    or installs): "scheduled" for an approved installation waiting for its time,
    "queued" for an approved one waiting for its slot, "updated" for a confirmed
    installation kept in the recently updated (intermediate version: updates) card,
    "downgrading" for a running downgrade, else the status itself (None: never checked)."""
    status = dev.get("status")
    if dev.get("planned") and status == STATUS_READY and not installing:
        return "scheduled"
    if installing and status == STATUS_READY:
        return "queued"
    if dev.get("updated") and status == STATUS_CURRENT:
        return "updated"
    if dev.get("downgrade") and status == STATUS_INSTALLING:
        return "downgrading"
    return str(status) if status else None


def can_retry(dev: Device) -> bool:
    """A failed installation (or a stored version offered while the manufacturer's server
    could not be asked) that keeps its file: "Install" offers it again."""
    return dev.get("status") == STATUS_ERROR and holds_file(dev)


def holds_file(dev: Device) -> bool:
    """True while the device holds its provided firmware file: ready, installing, a
    failed installation that can be retried (marker install_failed), or a stored
    version offered for a manual installation because the manufacturer's server
    could not be asked (marker store_fallback) – both end with the next check of the
    device (a check that fails before it asks the server discards a store fallback); a
    downgrade discards it too."""
    if not dev.get("file"):
        return False
    if dev.get("status") in PENDING:
        return True
    failed = dev.get("status") in (STATUS_ERROR, STATUS_ASLEEP)
    return failed and bool(dev.get("install_failed") or dev.get("store_fallback"))


SUPERVISOR = "http://supervisor"  # Supervisor API (Core API proxy below /core)

SUPERVISOR_TIMEOUT = aiohttp.ClientTimeout(total=15)


def supervisor_headers(token: str) -> dict[str, str]:
    """Headers of a request to the Supervisor API (and the Core API proxy below /core)
    with the Supervisor token of this app; never logged."""
    return {"Authorization": f"Bearer {token}"}


async def supervisor_get(session: aiohttp.ClientSession, token: str, path: str) -> Any:
    """JSON answer of a GET to the Supervisor API at path (for example /addons/self/info),
    whatever its content type. An HTTP error status raises aiohttp.ClientResponseError, a
    body that is no JSON a ValueError; the caller logs and handles both."""
    headers = supervisor_headers(token)
    async with session.get(f"{SUPERVISOR}{path}", headers=headers, timeout=SUPERVISOR_TIMEOUT) as resp:
        resp.raise_for_status()
        return await resp.json(content_type=None)

# Largest WebSocket message accepted from Home Assistant: the device registry lists the
# devices of all integrations in one message (aiohttp's default of 4 MiB is too small
# for very large installations)
REGISTRY_MAX = 32 * 1024 * 1024  # bytes
# Readable name of a Core WebSocket list request in error texts (unknown ones: the request)
HA_REQUEST_NAMES = {
    "config/device_registry/list": "device registry",
    "config/entity_registry/list": "entity registry",
    "config/area_registry/list": "area registry",
    "config_entries/get": "config entries",
    "config_entries/flow/progress": "discovery flows",
}
# Seconds a Home Assistant answer (device registry, battery sensors, areas) is reused by
# single checks; a full check and "Try again" always ask anew (see ManagerCore._ha_cached)
HA_CACHE_S = 60

# Pages of the Home Assistant frontend: the page of this app (its info card has the
# "Changelog" link next to the version) and, if the slug is unknown, the list of apps
APP_PAGE = "/config/app/{slug}/info"
APP_LIST_PAGE = "/config/apps"
APP_SLUG_RE = re.compile(r"^[a-z0-9_]{1,64}$")  # slug as the Supervisor reports it
DOWNLOAD_PORT_KEY = "8098/tcp"  # container port of the download server (config.yaml "ports")
MAX_PORT = 65535  # highest TCP port

# Per-device activity during a check (memory only, shown in the device row)
ACTIVITY_WAITING = "waiting"  # part of the running check, not yet reached

ACTIVITY_CHECKING = "checking"  # device / manufacturer server is being queried

ACTIVITY_DOWNLOADING = "downloading"  # firmware for this device is being downloaded

ACTIVITY_RELOADING = "reloading"  # Reload Device Info is reading the device

ACTIVITY_SERVER = "server"  # the check waits for the answer of the Shelly update server

ACTIVITY_RESTARTING = "restarting"  # shown in the device row while Manager.restarting holds the device
RESTART_END_S = 150  # longest wait of a check for a restart from the app (watch_restart ends it within 2 minutes)

# Why a device cannot be changed, checked or updated right now: one code per reason. The
# state of every device names it (public_state: edit_blocker, menu_blocker, install_blocker,
# downgrade_blocker, plan_blocker, probe_blocker), the app-wide buttons Check now, Run now
# and Back up now name theirs (scan_blocker, run_blocker, backup_blocker); the UI translates
# the code, the API refuses with the text below.
BLOCK_INSTALLING = "installing"  # the device is installed (or waits for its slot)
# the device is checked (single check, or its turn in the full check); app-wide: single checks run
BLOCK_CHECKING = "checking"
BLOCK_RELOADING = "reloading"  # Reload Device Info reads the device
BLOCK_RESTORING = "restoring"  # a backup is being restored to the device
BLOCK_RESTARTING = "restarting"  # restarted from the app, waiting for its answer
BLOCK_NOT_CHECKED = "not_checked"  # never reached: no address or generation known
BLOCK_SCANNING = "scanning"  # the full check runs
# Further reasons of the installation and the downgrade (texts: Installs.install_block_text,
# FirmwareStore.downgrade_blocker)
BLOCK_SCHEDULE = "schedule_running"  # a schedule of the Schedules tab runs
BLOCK_DOWNLOAD_BASE = "download_base"  # the download base URL is not set or not usable
BLOCK_IGNORED = "ignored"  # the device is ignored
BLOCK_GEN1 = "gen1_disabled"  # Gen1 device while Gen1 updates are disabled in the settings
BLOCK_NOT_PROVIDED = "not_provided"  # no update is provided for the device (anymore)
BLOCK_PLANNED = "planned"  # an installation of the device is scheduled ("Install at")
BLOCK_DOWNGRADE_GEN1 = "gen1"  # downgrades are offered for Gen2+ only
BLOCK_DOWNGRADE_OFF = "off"  # the option "Allow downgrades" is off
BLOCK_DOWNGRADE_FALLBACK = "store_fallback"  # a stored version is offered without the update server's answer
BLOCK_REMOVED = "removed"  # removed from Home Assistant: no "Install at" (the plan would lapse at its time)
BLOCK_STORE_IMPORT = "store_import"  # a store or backup import stores its files (text: "Import in progress")
BLOCK_BACKUP_RUN = "backup_running"  # "Back up now" for several devices runs
BLOCK_FIRST_START = "first_start"  # the first-start question (import a firmware store or backups?) is not answered
BLOCK_CERTIFICATE = "certificate"  # certificate not trusted yet or changed, or HTTPS switched off (needs_review)
BLOCK_OTHER_SHELLY = "other_shelly"  # a check found another Shelly at its address (other_shelly_found)
BLOCK_SETTING = "setting"  # settings of the device are being written (setting_actions)
BLOCKER_TEXTS = {
    BLOCK_INSTALLING: "Installation in progress – please try again afterwards",
    BLOCK_CHECKING: "Device is being checked – please try again afterwards",
    BLOCK_RELOADING: "Device info is being reloaded – please try again in a moment",
    BLOCK_RESTORING: "A backup is being restored – please try again afterwards",
    BLOCK_RESTARTING: "The Shelly is restarting – please try again in a moment",
    BLOCK_NOT_CHECKED: "Device has not been checked successfully yet",
    BLOCK_SCANNING: "Check in progress – please try again afterwards",
    BLOCK_REMOVED: "“Install at” is not possible: the device was removed from Home Assistant",
    BLOCK_STORE_IMPORT: "Import in progress – please try again in a moment",
    BLOCK_BACKUP_RUN: "A backup run is in progress – please wait",
    BLOCK_CERTIFICATE: "The certificate of the Shelly needs your review",
    BLOCK_OTHER_SHELLY: ANOTHER_SHELLY,
    BLOCK_SETTING: "Settings are being changed – please try again in a moment",
}

# Why a run for multiple devices (one setting, HTTPS certificates) sends no request to a device
# after its last check (health_blocker): a battery device asleep, a device not reachable, another
# error of the device itself (marker device_failed; an error of the Shelly update server, of the offer
# or its file, or a failed installation is none). The UI translates the code, the run shows the text
# as its reason.
HEALTH_BLOCK_ASLEEP = "asleep"  # status STATUS_ASLEEP: the battery device sleeps
HEALTH_BLOCK_UNREACHABLE = "unreachable"  # marker unreachable of the last check
HEALTH_BLOCK_ERROR = "device_error"  # status STATUS_ERROR with the marker device_failed
HEALTH_BLOCK_TEXTS = {
    HEALTH_BLOCK_ASLEEP: "battery device asleep – wake it up and check it first",
    HEALTH_BLOCK_UNREACHABLE: "not reachable at the last check – check it first",
    HEALTH_BLOCK_ERROR: "error at the last check – check it first",
}

PART_PREFIX = ".part-"  # temporary download files (see shelly_cloud._store)

# ASCII punctuation: escaped with a backslash in texts of the Home Assistant notification,
# which renders Markdown (links, images, emphasis, HTML, autolinks); shown unchanged
MARKDOWN_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")


def markdown_text(value: object, limit: int = 64) -> str:
    """A device name or version as literal text in Markdown: control and format
    characters removed (see shelly.plain), every ASCII punctuation character escaped."""
    return MARKDOWN_PUNCTUATION.sub(r"\\\1", plain(value, limit))

SOURCE_DOWNLOAD = "download"  # downloaded from the manufacturer by a check

SOURCE_UPLOAD = "upload"  # uploaded manually in the Firmware tab

# Taken over from a store import: unverified like an upload (the seal of an export only
# proves knowledge of its password, not who made it) until a manufacturer offer names
# its SHA-256; it never replaces a manufacturer download otherwise
SOURCE_IMPORT = "import"

# download_base_url problems that block installations
DOWNLOAD_BASE_MESSAGES = {
    "missing": "Installations are disabled: set the download base URL (LAN IP address of Home "
    "Assistant and port 8098) in the Settings tab.",
    "not_private": "Installations are disabled: the IP address of the download base URL is not in a "
    "private network (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7). Correct it in the "
    "Settings tab.",
    "invalid": "Installations are disabled: the download base URL is not a valid address "
    "(http(s)://host:port, letters, digits, dots and hyphens in the host). Correct it in the Settings tab.",
}

# No check before the first-start question is answered (fresh installation)
FIRST_START_BLOCK = "Not before the first-start question is answered: import a firmware store or backups, or skip it"


def severity_of(err: BaseException) -> str:
    """Log severity of a device error: authentication errors, a device that requires
    HTTPS, a certificate that needs a review, a pinned device that no longer answers over
    HTTPS, another Shelly at the address (all stay until the user acts) and internal errors
    are errors; unreachable devices, timeouts and temporary/missing data warnings."""
    if isinstance(err, (AuthError, HttpsRequiredError, HttpsGoneError, OtherDeviceError, *CERTIFICATE_ERRORS)):
        return "error"
    if not isinstance(err, (TimeoutError, ShellyError, aiohttp.ClientError, OSError)):
        return "error"
    return "warning"


def unreachable(err: BaseException) -> bool:
    """True if the device did not answer at all (timeout, connection failure) – not
    for an answer the device gave, e.g. a refused password, and never for a certificate
    that needs a review (the device answered the TLS handshake, or nothing was sent)."""
    if isinstance(err, CERTIFICATE_ERRORS):
        return False
    return isinstance(err, (TimeoutError, aiohttp.ClientConnectionError, OSError))


def https_refused(err: BaseException) -> bool:
    """True if a request over HTTPS failed because the device refused the connection or
    the TLS handshake failed – never for a timeout (the device may just be offline) and
    never for a certificate other than the pinned one (CertificateChangedError)."""
    if isinstance(err, aiohttp.ClientConnectorCertificateError):
        return False
    if isinstance(err, aiohttp.ClientSSLError):
        return True
    return isinstance(err, aiohttp.ClientConnectorError) and isinstance(
        err.os_error, (ConnectionRefusedError, ConnectionResetError, ssl.SSLError)
    )


def unexpected_text(err: BaseException) -> str:
    """Status message for an error no code path expects (e.g. a device answer of an
    unexpected shape): names the error type; the traceback is in the app log."""
    return clip(f"Unexpected error ({type(err).__name__}: {error_text(err, 300)}) – see the app log", 500)


# Requests one download through a link may make with its token (Pending.use): the Home Assistant app
# on Android reads the start of the answer in its WebView, breaks it off and asks for the link again
# through the download manager of the system
DOWNLOAD_REQUESTS = 3
# Seconds the token of a download through a link still serves its remaining requests after one sent
# the file completely (Pending.sent; never beyond its time): Home Assistant's Ingress proxy reads an
# answer of up to about 4 MB completely before it passes it on, so the request the WebView broke off
# counts as sent and the download manager's request that follows must still be served
DOWNLOAD_GRACE_S = 30


def first_request(payload: dict[str, Any]) -> bool:
    """True for the first request of a download through a link that got payload (Pending.use),
    False for every request after it (it is logged and becomes an event once)."""
    first = "requested" not in payload
    payload["requested"] = True
    return first


class Pending:
    """What a dialog holds for a short time under a random token: a staged file, a
    prepared download or export (memory only; a file it names lies below /data).

    One rule for all of them: a wrong token is refused and drops nothing (it can only
    come from an outdated tab – 128 bit are not guessed); the payload is dropped
    exactly when its time is up, and on_drop removes what it left on disk; take uses
    it up (a confirmed import). A download through a link reads it with use: one request
    more of at most DOWNLOAD_REQUESTS (a download manager that asks for the link again after
    the browser broke its own request off); sent ends it DOWNLOAD_GRACE_S after the file was
    sent completely. Creating a new one drops the one held before."""

    def __init__(self) -> None:
        """Nothing held."""
        self.payload: dict[str, Any] | None = None  # None while nothing is held; use get/take
        self._token = ""
        self._uses = 0  # requests that used the payload held (see use)
        self._ttl = 0.0
        self._deadline = 0.0
        self._on_drop: Callable[[dict[str, Any]], None] | None = None
        self._timer: asyncio.TimerHandle | None = None

    def create(
        self, payload: dict[str, Any], ttl: float, on_drop: Callable[[dict[str, Any]], None] | None = None
    ) -> str:
        """Hold payload for ttl seconds; returns its new token."""
        self.drop()
        self.payload, self._token, self._ttl, self._on_drop = payload, secrets.token_hex(16), ttl, on_drop
        self.renew()
        return self._token

    def renew(self) -> None:
        """The full time again from now (the next step of a dialog gets all of it)."""
        if self.payload is None:
            return
        self._expire_in(self._ttl)

    def _expire_in(self, seconds: float) -> None:
        """The payload held is dropped in seconds from now."""
        self._deadline = time.monotonic() + seconds
        if self._timer is not None:
            self._timer.cancel()
        try:
            self._timer = asyncio.get_running_loop().call_later(max(seconds, 0), self.drop)
        except RuntimeError:  # no event loop (direct calls): get and take check the time
            self._timer = None

    def get(self, token: object) -> dict[str, Any] | None:
        """The payload held under token; None if nothing is held, its time is up or the
        token is another one (nothing is dropped then)."""
        if self.payload is not None and time.monotonic() >= self._deadline:
            self.drop()
        if self.payload is None or not same_secret(token, self._token):
            return None
        return self.payload

    def use(self, token: object) -> dict[str, Any] | None:
        """As get, for one request of a download through a link: at most DOWNLOAD_REQUESTS
        requests get the payload, the last of them leaves nothing held (on_drop is not
        called). The payload stays held for the next request until its time is up or
        DOWNLOAD_GRACE_S after the download was sent completely once (sent)."""
        payload = self.get(token)
        if payload is not None:
            self._uses += 1
            if self._uses >= DOWNLOAD_REQUESTS:
                self._clear()
        return payload

    def sent(self, token: object) -> None:
        """A download through a link was sent completely under token: the payload serves its
        remaining requests (use) DOWNLOAD_GRACE_S seconds more at most – never beyond its time –,
        then nothing is held (on_drop is not called: the download used what the payload names).
        Another token changes nothing; a later complete transfer does not extend the time."""
        if self.get(token) is None:
            return
        self._on_drop = None
        if self._deadline - time.monotonic() > DOWNLOAD_GRACE_S:
            self._expire_in(DOWNLOAD_GRACE_S)

    def take(self, token: object) -> dict[str, Any] | None:
        """As get, and nothing is held afterwards. on_drop is not called: the caller
        uses what the payload names (or removes it)."""
        payload = self.get(token)
        if payload is not None:
            self._clear()
        return payload

    def drop(self) -> None:
        """Forget the payload and remove what it left behind (on_drop)."""
        payload, on_drop = self.payload, self._on_drop
        self._clear()
        if payload is not None and on_drop is not None:
            on_drop(payload)

    def _clear(self) -> None:
        """Nothing held any more; the timer is stopped."""
        if self._timer is not None:
            self._timer.cancel()
        self.payload, self._token, self._on_drop, self._timer, self._uses = None, "", None, None, 0


def battery_sensor(entity: object) -> TypeGuard[dict[str, Any]]:
    """True for an entry of Home Assistant's entity registry that is a battery sensor of a
    Shelly device: platform shelly, a sensor, unique ID "<mac>-<component>-battery" and a
    device ID (see ManagerCore._read_battery_devices)."""
    if not isinstance(entity, dict) or entity.get("platform") != "shelly":
        return False
    unique_id = entity.get("unique_id")
    return (
        isinstance(unique_id, str)
        and unique_id.endswith("-battery")
        and str(entity.get("entity_id") or "").startswith("sensor.")
        and isinstance(entity.get("device_id"), str)
    )


def _only_battery_sensors(value: dict[str, Any]) -> dict[str, Any] | None:
    """object_hook of json.loads for the entity registry: an entry (an object with
    entity_id and unique_id) that is no battery_sensor becomes None as soon as it is read,
    every other object stays. The registry holds every entity of Home Assistant (thousands),
    the app needs a few of them."""
    if "entity_id" in value and "unique_id" in value and not battery_sensor(value):
        return None
    return value


# List requests whose answer is reduced while it is read (json.loads object_hook): entries the
# hook turns into None are left out of the answer (HaConnection.request)
HA_REQUEST_HOOKS: dict[str, Callable[[dict[str, Any]], dict[str, Any] | None]] = {
    "config/entity_registry/list": _only_battery_sensors,
}


class HaConnection:
    """One Core WebSocket connection to Home Assistant (through the Supervisor proxy) for
    the list requests of one check (see ManagerCore._ha_reads).

    The socket opens and authenticates on the first request (greeting auth_required, then
    the token, then auth_ok); the requests follow one after another on it with IDs counted
    from 1, as Home Assistant requires per connection, and messages with other IDs are
    skipped. A refused request (success false) is a ShellyError and keeps the socket; any
    other failure (timeout, a socket closed by the other side, a frame that is not a JSON
    object, a failed sign-in) closes it, and the next request opens a new one. A request
    that was sent is never repeated. close ends the connection for good: a request made
    afterwards (a task that inherited the scope) uses a socket of its own that is closed
    right after its answer, so no socket outlives its scope."""

    def __init__(self, session: aiohttp.ClientSession, token: str, since: float | None) -> None:
        """Nothing is opened yet. since: start (time.monotonic) of a scope that asks
        anew – answers asked for before it are not reused; None: answers of up to
        HA_CACHE_S are reused (see ManagerCore._ha_cached)."""
        self.since = since
        self.finished = False  # set by close: this connection opens no socket any more
        self._session = session
        self._token = token
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._last_id = 0  # ID of the last request sent on the open socket
        self._lock = asyncio.Lock()  # one request at a time on the socket

    async def request(self, request: str, **params: str) -> list[Any]:
        """Answer of one list request (params are added to it); anything but a
        successful list answer is a ShellyError (or the timeout / connection error).
        The answer to a request of HA_REQUEST_HOOKS holds only the entries its hook keeps."""
        async with self._lock:
            if self.finished:  # the scope has ended: one request on a socket of its own
                single = HaConnection(self._session, self._token, None)
                try:
                    return await single.request(request, **params)
                finally:
                    await single.close()
            try:
                answer = await self._exchange(request, params)
            except BaseException:  # the state of the socket is unknown: never used again
                await self._drop()
                raise
        if not answer.get("success"):
            raise ShellyError(clip(answer.get("error")))
        result = answer.get("result")
        if not isinstance(result, list):
            return []
        return [entry for entry in result if entry is not None] if request in HA_REQUEST_HOOKS else result

    async def close(self) -> None:
        """End of the scope: the socket is closed (after the request that is running)
        and never opened again."""
        async with self._lock:
            self.finished = True
            await self._drop()

    async def _exchange(self, request: str, params: dict[str, str]) -> dict[str, Any]:
        """Send one request (opening the socket if none is open) and return Home
        Assistant's answer to its ID."""
        ws = self._ws
        if ws is None or ws.closed:
            ws = await self._open(request)
        self._last_id += 1
        await ws.send_json({"id": self._last_id, "type": request, **params})
        while True:
            msg = await self._receive(ws, request)
            if msg.get("id") == self._last_id:
                return msg

    async def _open(self, request: str) -> aiohttp.ClientWebSocketResponse:
        """A new authenticated socket; the token is sent only after the greeting
        auth_required. request: the list request that needs it (for error texts)."""
        await self._drop()  # e.g. closed by the other side since the last request
        ws_url = SUPERVISOR.replace("http", "ws", 1) + "/core/websocket"
        ws = await self._session.ws_connect(
            ws_url, timeout=aiohttp.ClientWSTimeout(ws_close=30), max_msg_size=REGISTRY_MAX
        )
        self._ws, self._last_id = ws, 0
        if (await self._receive(ws, request)).get("type") != "auth_required":
            raise ShellyError("Unexpected WebSocket greeting")
        await ws.send_json({"type": "auth", "access_token": self._token})
        if (await self._receive(ws, request)).get("type") != "auth_ok":
            raise ShellyError("Authentication with Home Assistant failed")
        return ws

    @staticmethod
    async def _receive(ws: aiohttp.ClientWebSocketResponse, request: str) -> dict[str, Any]:
        """Next JSON object from Home Assistant (at most 30 s); anything else is a
        ShellyError. request: the list request it belongs to (for error texts)."""
        msg = await ws.receive(timeout=30)
        if msg.type is not aiohttp.WSMsgType.TEXT:
            # e.g. closed by aiohttp because the message exceeds REGISTRY_MAX
            name = HA_REQUEST_NAMES.get(request, request)
            raise ShellyError(f"Home Assistant did not answer the {name} request ({msg.type.name})")
        try:
            data = json.loads(msg.data, object_hook=HA_REQUEST_HOOKS.get(request))
        except ValueError:
            raise ShellyError("Unreadable answer of Home Assistant") from None
        if not isinstance(data, dict):
            raise ShellyError("Unexpected answer of Home Assistant")
        return data

    async def _drop(self) -> None:
        """Close the open socket, if any (the next request opens a new one)."""
        ws, self._ws = self._ws, None
        if ws is not None:
            await ws.close()


# HaConnection of the running check's scope (ManagerCore._ha_reads). A context variable,
# not an attribute: parallel single checks and "Try again" run as separate tasks, each
# with a scope of its own.
_HA_READS: contextvars.ContextVar[HaConnection | None] = contextvars.ContextVar("ha_reads", default=None)


def _ha_usable(started: float, since: float | None) -> bool:
    """True if a Home Assistant answer whose request started at started (time.monotonic)
    may be reused: younger than HA_CACHE_S and, in a scope that asks anew (since), asked
    for at or after that scope started."""
    return time.monotonic() - started < HA_CACHE_S and (since is None or started >= since)


class ManagerCore:
    """State of all Shellys, its persistence and the services every layer needs."""

    def __init__(
        self,
        options: dict[str, Any],
        session: aiohttp.ClientSession,
        token: str,
        pins: CertificatePins | None = None,
    ) -> None:
        """Apply the options and load the stored state, passwords, changelogs and log."""
        options = app_options.with_defaults(options)
        self.options = options  # complete option set, needed to save changes
        # Random mark of this app start: the Settings tab reloads once it changes (restart done)
        self.start_id = secrets.token_hex(8)
        self.check_days = int(options["check_interval_days"])
        self.check_time = options["check_time"]
        self.tz, self.tz_name = schedule.local_zone()
        # Optional, no default: installations are refused while it is unset
        self.download_base = (options.get("download_base_url") or "").rstrip("/") or None
        self.restrict_downloads = bool(options["restrict_downloads_to_devices"])
        self.gen1_enabled = bool(options["gen1_updates_enabled"])
        self.allow_downgrade = options.get("allow_downgrade") is True  # optional, missing = off
        # Gen2+: also offer the beta versions of the Shelly update server (optional, missing = off)
        self.beta_firmware = options.get("beta_firmware") is True
        # Host name column: look up host names at every check (off: no lookup, no column)
        self.resolve_host_names = options["resolve_host_names"] is True
        self.import_max = int(options["import_max_mb"]) * 1024 * 1024  # bytes; largest store or backup import
        # Gen2+: also store the version a device runs while Shelly still offers it (way back)
        self.keep_installed = options["keep_installed"] is True
        # A new version is offered only once it is this many days old (build date); 0 = at once
        self.offer_after_days = int(options["offer_after_days"])
        # Backups of the device settings: one before every installation, and how many
        # of the newest are kept per device (see manager_backups)
        self.backup_before_install = options["backup_before_install"] is True
        self.backup_keep = int(options["backup_keep"])
        self.session = session
        self.token = token
        self.pins = pins  # certificate pins for shelly.cloud
        self.app_slug: str | None = None  # slug of this app (Supervisor), read on first use
        # Host port of the download server as the Supervisor maps it (None: switched off in
        # Home Assistant); host_port_known is False while the Supervisor could not be read
        self.host_port: int | None = None
        self.host_port_known = False
        self.lock = asyncio.Lock()  # check (exclusive)
        self.install_slots = asyncio.Semaphore(int(options.get("max_parallel_installs", 5)))
        self.installing: set[str] = set()  # device IDs: running or waiting
        # Device ID -> running step of its installation (see Installs.install_step_view; memory only)
        self.install_steps: dict[str, dict[str, Any]] = {}
        self.last_scan: int | None = None
        # Time of the last full check that ran through (sensor last_check of Home Assistant; None:
        # never) and whether the last full check failed; both persisted
        self.last_full_check: int | None = None
        self.last_check_failed = False
        # Full check started by the event of Home Assistant (Checks.check_from_ha; memory only,
        # cancelled by main.run_ha_events when it ends), the start of the last such check and the
        # last time a discarded event was written to the activity log (time.monotonic)
        self.ha_check: asyncio.Task[bool] | None = None
        self.ha_check_at: float | None = None
        self.ha_discard_logged_at: float | None = None
        self.devices: dict[str, Device] = {}  # HA device ID -> state
        # file name -> {"served": {ip: n}, "rejected": {ip, ...}, "attributed": {device id: n}}
        # ("attributed": GETs from an address of no known device while only that device installed the file)
        self.downloads: dict[str, dict[str, Any]] = {}
        self.firmware: dict[str, FirmwareMeta] = {}  # file name -> metadata of the stored firmware
        self.activity: dict[str, str] = {}  # HA device ID -> ACTIVITY_* while a check or a reload runs
        # HA device ID -> section (updates or beta) the device had when its check started: it
        # stays there until the check of the device ends (shown_section; memory only)
        self.kept_sections: dict[str, str] = {}
        self.progress: dict[str, Any] | None = None  # running full check: {"kind", "total", "done", "errors", "phase"}
        self.device_checks: dict[str, str] = {}  # HA device ID -> "queued"/"running" (single-device checks)
        self.storage_error: str | None = None  # last failure writing state.json (shown in the UI)
        # Set at start if the state file was missing or unreadable although the app
        # was installed before (see _load); shown in the UI until the next restart
        self.state_warning: str | None = None
        self.settings_warning: str | None = None  # settings file damaged or with invalid values (set by main)
        # Files in the firmware folder the store does not list (name -> size): never
        # deleted automatically, listed in the Firmware tab for a manual deletion
        # (see FirmwareStore.adopt_files and cleanup_firmware); the names are
        # persisted so that a file is reported in the log only once
        self.unknown_files: dict[str, int] = {}
        # Shellys of other integrations (Bluetooth, Zigbee, Matter, MQTT) and BLU devices
        # behind a Shelly gateway: read-only list for the UI, taken from the registry at
        # every check (see manager_checks.other_shellys); persisted
        self.others: list[dict[str, Any]] = []
        # Shellys Home Assistant knows but the app does not list, with the reason:
        # {"listed": n, "missing": [{"name", "model", "reason"}]} (MISSING_*), taken
        # at every full check (see Checks._update_listing); persisted
        self.listing: dict[str, Any] = {"listed": 0, "missing": []}
        self._state_file_valid = False  # state.json holds a state this run read or wrote
        # Gen1 store entries of a state written by 3.8.0 or older are marked as imported
        # once at the start (FirmwareStore.mark_gen1_imported): imports of these versions
        # were stored as downloads and cannot be told apart
        self.gen1_marking_due = False
        self.schedule: dict[str, Any] = {}  # automatic check schedule (see schedule.py), persisted
        # Schedules of the Schedules tab (see timetable.py), persisted; the name of the
        # schedule whose run is going on (memory only, see manager_schedules)
        self.schedules: list[dict[str, Any]] = []
        self.schedule_running: str | None = None
        # Devices whose installation result is notified by the caller (a scheduled
        # installation sends one notification of its own), memory only
        self.notify_muted: set[str] = set()
        self.reloading: set[str] = set()  # device IDs whose Reload Device Info is running
        # Device IDs whose running check has passed its requests to the device itself (Checks._scan_device):
        # an error after that (Shelly update server, offer, file) is no error of the device, memory only
        self.offer_phase: set[str] = set()
        # Restarted from the app until it answers again (event set: the restart ended), memory only
        self.restarting: dict[str, asyncio.Event] = {}
        self.password_actions: dict[str, int] = {}  # device IDs: running password actions (count)
        # device IDs: running writes of settings (count; DeviceSettings.change_settings), see device_busy
        self.setting_actions: dict[str, int] = {}
        # Set when the last write of the device ends; exists only while a check waits (settings_end)
        self._settings_ended: dict[str, asyncio.Event] = {}
        self._trusting: set[str] = set()  # device IDs whose certificate is being trusted (read again)
        self._duplicate_of: dict[str, str] = {}  # second registry entry of a Shelly -> kept ID (last read)
        # Device whose backup is being restored (one at a time): nothing else touches it meanwhile
        self.restoring: set[str] = set()
        # "Back up now" for several devices and the running or last restore, for the
        # dialogs of the UI (memory only, see manager_backups)
        self.backup_job: dict[str, Any] | None = None
        self.restore_job: dict[str, Any] | None = None
        # Keys of the device backups of the last run that are not stored: memory only, kept
        # until the result dialog confirms them as saved (Backups.take_run_keys can fetch them
        # again until then, clear_backup_run with keys_saved drops them; gone after a restart
        # of the app); the key of a running restore of a device backup
        self._run_keys: list[dict[str, str]] = []
        self._restore_key: str | None = None
        # Setting a default configuration (one device at a time) for its dialog: device, step,
        # result (memory only, never the password); the password of the running one
        self.default_config_job: dict[str, Any] | None = None
        self._default_password: str | None = None
        self._default_typed = False  # the password of the running one was typed (stored after success)
        self._default_removing: set[str] = set()  # devices whose default configuration is being removed
        # Setting up, replacing or removing the HTTPS certificate of a Shelly (one job app-wide)
        # for its dialog: device, kind, step, result (memory only; the private key of a new
        # certificate lives only inside the running job, see Installs.run_certificate_job)
        self.cert_job: dict[str, Any] | None = None
        # Set when the running certificate run (cert_job with "run") ends; None while none runs.
        # A full check waits for it (Checks.scan)
        self.cert_run_ended: asyncio.Event | None = None
        # Devices held by the check after a failed default configuration (reserved, waiting or
        # running): a scheduled check waits for them (Checks.scan) instead of being cancelled
        self._rechecks: set[str] = set()
        self._backup_download = Pending()  # prepared download of one backup
        self._backup_import = Pending()  # staged backup file of an import
        # Offered file (ProvideKey) -> running provide task (single flight)
        self._provisions: dict[ProvideKey, asyncio.Future[tuple[str, str, int]]] = {}
        # Offered file (ProvideKey) -> devices waiting for that provide task (full and
        # single-device checks alike); all of them show "downloading" while it downloads
        self._provision_waiters: dict[ProvideKey, set[str]] = {}
        self._fetching: set[ProvideKey] = set()  # provide tasks that are downloading right now
        # Answers of Home Assistant reused by single checks (see _ha_cached; memory only):
        # key ("devices", "batteries", "areas") -> (time.monotonic when its request
        # started, answer); the timer that drops it after HA_CACHE_S; the read running
        # for a key (start time, result shared by every caller waiting for it)
        self._ha_cache: dict[str, tuple[float, object]] = {}
        self._ha_drop: dict[str, asyncio.TimerHandle] = {}
        self._ha_reading: dict[str, tuple[float, asyncio.Future[object]]] = {}
        self._downloads_running = 0  # for the progress phase of a parallel check
        # Running checks only (cleared when no check runs anymore, see _release_check_state):
        # file name -> shared checksum verification of a stored file (single flight)
        self._verifying: dict[str, asyncio.Future[bool]] = {}
        # file name -> manufacturer URL of a firmware downloaded by this check
        self._fresh: dict[str, str] = {}
        # User shown in the log for the downloads: of the full check ("Schedule" for
        # scheduled checks) and per device of a single-device check
        self._scan_user: str | None = None
        self._check_users: dict[str, str] = {}
        # Reference request of the running checks (shared by parallel single-device
        # checks): does the manufacturer's server still answer with the next step for
        # an installed version (see Checks)?
        self._header_check: asyncio.Future[bool | None] | None = None
        self._header_got = ""  # version the reference request was answered with
        # Devices that installed an intermediate version: checked again at once
        self._step_checks: set[str] = set()
        # Backup made right before the running installation of a device (ID), for the
        # comparison after the update (see Backups.compare_after_update)
        self._before_backups: dict[str, str] = {}
        self._upload = Pending()  # staged manual upload (see stage_upload_part)
        self._upload_lock = asyncio.Lock()  # one upload transfer at a time
        self._export = Pending()  # prepared store export (see prepare_export)
        self._import = Pending()  # staged store import (see stage_import_part)
        self._backup_store_export = Pending()  # prepared backup export (see prepare_backup_store_export)
        self._backup_store_import = Pending()  # staged backup import (see stage_backup_store_import_part)
        # One build of a store export / of a backup export at a time (the requests of one token build one
        # after the other, so the free-space check of each counts the files written before it)
        self._export_build_lock = asyncio.Lock()
        self._backup_export_build_lock = asyncio.Lock()
        # One import transfer / check / confirmation at a time (store and backup import alike)
        self._import_lock = asyncio.Lock()
        self._import_storing = False  # a store or backup import is storing its files
        # File transfers in parts (upload, store and backup import) that are not complete
        # yet, by kind; memory only (see Transfers._receive_part)
        self._receiving: dict[str, dict[str, Any]] = {}
        # First start of a fresh installation (no state.json): no check runs until the
        # user answered the import question (import a store or skip); persisted
        self.first_start_open = False
        self.first_start_notified = False  # the HA notification about the question was sent
        # An import confirmed while the question stays open for the other import of the
        # welcome dialog (see Transfers._answer_first_start); persisted with the question
        # (missing in older states = no such import)
        self.first_start_imported = False
        # Card "Getting started" of the Devices tab: shown on a fresh installation until
        # the user hides it; persisted (missing in older states = not shown)
        self.getting_started = False
        # Result of the last connection test of the download server (see
        # Installs.run_connection_test): {"at", "ok", "url", "device", "ip", "seconds", "error"};
        # persisted, valid only while "url" is the current download base URL
        self.connection_test: dict[str, Any] | None = None
        # Last complete download of a firmware file by a Shelly during its installation
        # (Installs.record_served): {"at", "url", "device"}; persisted, valid only while
        # "url" is the current download base URL
        self.last_download: dict[str, Any] | None = None
        # Running connection test (memory only): {"token", "ip", "fetched", "from"}
        self._test: dict[str, Any] | None = None
        # Set whenever the schedule changes (check finished): wakes the scheduler in
        # main.py instead of letting it poll every minute.
        self.schedule_changed = asyncio.Event()
        # Set whenever a schedule or a scheduled installation changes: wakes the loop of
        # the Schedules tab in main.py (run_timetable)
        self.timetable_changed = asyncio.Event()
        # Set whenever something the Home Assistant sensors show changes (check finished,
        # check or installation started or ended, sensor options changed): wakes the
        # sensor loop in main.py (run_ha_sensors). A separate Event because run_schedule
        # clears schedule_changed.
        self.sensors_changed = asyncio.Event()
        data_paths.FW_DIR.mkdir(parents=True, exist_ok=True)
        self._remove_partial_downloads()
        self.changelogs = Changelogs(data_paths.CHANGELOG_FILE)
        self.events = EventLog(data_paths.EVENTS_FILE, options["log_retention_days"], options["log_entry_limit"])
        # The key of the backup store is the key of the app: it also seals the device passwords
        self.backups = BackupStore(data_paths.BACKUP_DIR)
        # Device passwords (sealed with the key of the app, see credentials.Credentials)
        self.credentials = Credentials(data_paths.CREDENTIALS_FILE, lambda: self.backups.key)
        # Keys of device backups while the option "Store keys of device backups" is on
        # (encrypted with the key of the backup store, see credentials.BackupKeys)
        self.backup_keys = BackupKeys(data_paths.BACKUP_KEYS_FILE, lambda: self.backups.key)
        # Passwords of default configurations while their storage is on (the same way)
        self.default_config_passwords = DefaultConfigPasswords(
            data_paths.DEFAULT_CONFIG_PASSWORDS_FILE, lambda: self.backups.key
        )
        self._load()
        self._rebuild_pins()
        self.schedule, changed = schedule.configure(
            self.schedule, self.check_days, self.check_time, time.time(), self.tz
        )
        if changed:  # new install or changed interval/time: anchor anew
            self.save()

    # ----------------------------------------------------------------------------------------- Persistence

    def _load(self) -> None:
        """Load the state of the last run.

        Neither a state file nor a backup = fresh installation. An unreadable state
        file is kept as state.damaged and the backup (state.bak: the save before the
        last one, see save) is loaded instead; so is the backup if only the state
        file is missing (the app was stopped between the two renames of save).
        Without any readable state the app starts with an empty device list and an
        empty store registry; the firmware files are read again from the disk at the
        start (see FirmwareStore.adopt_files) – no file is ever removed for that.
        A stored device address (origin) that is not an IP address inside the private
        networks, or one of Home Assistant itself (shelly_net.lan_origin), is dropped with
        a warning: nothing is sent to it,
        the next check takes the address of the device registry. Device fields and store
        entries of another type are dropped with a warning (_check_device_fields,
        _check_firmware_entries), so a damaged state cannot break the lists at every call."""
        state_file = data_paths.STATE_FILE
        backup = state_file.with_suffix(".bak")
        try:
            self._apply_state(self._read_state(state_file))
            self._state_file_valid = True
        except FileNotFoundError:
            if not backup.is_file():
                self.first_start_open = True  # fresh installation (also after an uninstall)
                self.getting_started = True
                return
            log.error("State file missing, loading the backup")
            self._load_backup(backup)
        except (ValueError, OSError) as err:
            log.error("State file unreadable, loading the backup: %s", err)
            with contextlib.suppress(OSError):
                state_file.replace(state_file.with_suffix(".damaged"))  # kept for a manual look
            self._load_backup(backup)
        self._check_firmware_entries()
        for dev in self.devices.values():
            self._check_device_fields(dev)
            # A restart during an installation leaves an unclear state
            if dev.get("status") == STATUS_INSTALLING:
                dev.update(status=STATUS_UNCLEAR, message="App was restarted during the installation")
            dev.pop("downgrade", None)  # marker of a running downgrade, memory semantics
            dev.pop("downgrade_from", None)  # and the section the device had before it
            if "planned" in dev and not timetable.check_plan(dev["planned"]):
                log.warning("%s: damaged scheduled installation dropped", plain(dev.get("name"), 64))
                dev.pop("planned")
            if "origin" in dev and not lan_origin(dev["origin"]):
                # Only an address inside the private networks that is not of Home Assistant
                # itself is ever contacted; the next check takes the address of the device
                # registry again
                log.warning("%s: stored address outside the local network dropped", plain(dev.get("name"), 64))
                dev.pop("origin")
            self._check_certificates(dev)

    @staticmethod
    def _check_device_fields(dev: Device) -> None:
        """Drop a field of a loaded device whose value has another type than the app
        stores (DEVICE_FIELD_CHECKS), with a warning: a state file edited by hand must
        not break the lists at every call; the next check of the device sets it again."""
        damaged = _damaged_fields(dev, DEVICE_FIELD_CHECKS)
        if damaged:
            # The name of the device while it is a text, else a neutral label (never the damaged value)
            name = dev.get("name") if "name" not in damaged else "Device with a damaged name"
            log.warning("%s: damaged device fields dropped: %s", plain(name, 64), ", ".join(damaged))
        for key in damaged:
            dev.pop(key)

    def _check_firmware_entries(self) -> None:
        """Check the loaded store entries, with a warning for each damaged one: an entry
        whose firmware ID, generation or version has another type (FIRMWARE_FIELD_CHECKS) is
        dropped (its file stays and is read back like an unlisted file); a size of another
        type is read again from the file (dropped if that fails); a kept changelog of
        another shape is checked like the changelog file (changelog.checked_version) and
        dropped if it is no object."""
        for name, meta in list(self.firmware.items()):
            damaged = _damaged_fields(meta, FIRMWARE_FIELD_CHECKS)
            if damaged:
                log.warning("Damaged store entry %s dropped (%s)", plain(name, 80), ", ".join(damaged))
                del self.firmware[name]
                continue
            size = meta.get("size")
            if size is not None and (not isinstance(size, int) or isinstance(size, bool) or size < 0):
                log.warning("Damaged size of the store entry %s read again from the file", plain(name, 80))
                try:
                    meta["size"] = (data_paths.FW_DIR / name).stat().st_size
                except OSError:
                    meta.pop("size")
            if "changelog" in meta:
                changelog = checked_version(meta["changelog"])
                if changelog != meta["changelog"]:
                    log.warning("Damaged changelog of the store entry %s checked", plain(name, 80))
                if changelog is None:
                    meta.pop("changelog")
                else:
                    meta["changelog"] = changelog

    @staticmethod
    def _check_certificates(dev: Device) -> None:
        """Drop a damaged certificate pin (tls), certificate of the last failed attempt
        (tls_seen), marker of HTTPS switched off (https_off), of a new IP (new_ip), of HTTPS
        on at a Shelly reached over http (https_on) or of a removal of the certificate taken
        without a restart (cert_removal, same shape as https_on) of a loaded device, with a warning (a state
        edited by hand); so is a damaged last complete download (served_ok). A device with a
        valid pin at an http origin (a state of an older version: a pinned device that moved
        and did not answer there) gets the https address of its IP with the marker new_ip –
        no request with credentials goes to it over http (see Checks._kept_https); it loses the
        marker https_on."""
        markers = (
            ("https_off", valid_https_off), ("new_ip", valid_https_off), ("https_on", valid_https_on),
            ("cert_removal", valid_https_on),
        )  # fmt: skip
        for key, valid in (("tls", valid_pin), ("tls_seen", valid_seen), *markers):
            if key in dev and not valid(dev[key]):
                log.warning("%s: damaged certificate data (%s) dropped", plain(dev.get("name"), 64), key)
                dev.pop(key)
        origin = dev.get("origin")
        if valid_pin(dev.get("tls")) and isinstance(origin, str) and origin and not is_https(origin):
            dev["origin"] = https_origin(origin)
            dev["new_ip"] = {"at": int(time.time())}
            dev.pop("https_on", None)  # marker of a Shelly reached over http only
            log.info("%s: pinned device at an http address – asked over HTTPS only", plain(dev.get("name"), 64))
        if "served_ok" in dev and not (valid_served(dev["served_ok"]) and "device" not in dev["served_ok"]):
            log.warning("%s: damaged download record dropped", plain(dev.get("name"), 64))
            dev.pop("served_ok")

    def _rebuild_pins(self) -> None:
        """Fill the certificate pin registry (device_tls) from the stored pins of all
        devices with an https origin, replacing the whole map (an origin a device left
        loses its pin). Several devices on one origin: a listed device wins over a
        removed one, then the pin trusted last (since, then the time at; a device
        without a pin ranks below any pinned one). Every device on the origin takes
        part: a listed device without a pin wins over a removed one with a pin, and its
        origin gets no pin (nothing is sent: CertificateUntrustedError). Called after
        every change of an origin, a pin or the marker removed."""
        best: dict[str, tuple[tuple[bool, str, int], str | None]] = {}
        for dev in self.devices.values():
            origin = dev.get("origin")
            if not is_https(origin):
                continue
            pin = dev.get("tls") if valid_pin(dev.get("tls")) else None
            key = str(origin).rstrip("/").lower()
            rank = (not dev.get("removed"), pin["since"] if pin else "", pin.get("at", 0) if pin else -1)
            if key not in best or rank > best[key][0]:
                best[key] = (rank, pin["sha256"] if pin else None)
        device_tls.set_pins({key: bytes.fromhex(sha) for key, (_rank, sha) in best.items() if sha is not None})

    @staticmethod
    def _pin_accepted(dev: Device) -> None:
        """A request of the device over its https origin succeeded: the certificate it
        presented is the pin of the origin. If that is the device's own pin, the
        certificate of a failed attempt (tls_seen) is dropped (the state is trusted
        again). Devices reached over http and pins of another device are left alone."""
        origin, pin = dev.get("origin"), dev.get("tls")
        if not is_https(origin) or not valid_pin(pin) or "tls_seen" not in dev:
            return
        registered = device_tls.pin_for(str(origin))
        if registered is not None and registered.digests == {bytes.fromhex(pin["sha256"])}:
            dev.pop("tls_seen", None)

    async def _note_certificate(self, dev: Device, err: BaseException) -> None:
        """A certificate error of the device (CERTIFICATE_ERRORS): keep the certificate it
        presents now as tls_seen (read by device_tls.read_certificate; best effort). If it
        cannot be read, a changed certificate keeps the fingerprint the handshake showed;
        nothing else changes. Other errors are ignored, and so is a certificate read during
        the attempt already (certificate_read)."""
        if not isinstance(err, CERTIFICATE_ERRORS) or not is_https(dev.get("origin")):
            return
        if isinstance(err, CertificateUntrustedError) and err.certificate_read:
            return  # read during the attempt already (Checks._unpinned_https_off)
        origin = str(dev["origin"])
        try:
            info = await device_tls.read_certificate(origin_ip(origin) or "", urlsplit(origin).port or 443)
        except (TimeoutError, OSError, ValueError) as read_err:
            log.info("%s: certificate not read: %s", plain(dev.get("name"), 64), error_text(read_err, 120))
            presented = getattr(err, "presented", None)
            if isinstance(presented, bytes) and len(presented) == 32:
                info = device_tls.CertificateInfo(presented, None, None, None)
            else:
                return
        dev["tls_seen"] = seen_entry(info)

    def _load_backup(self, backup: Path) -> None:
        """Load the backup because the state file is missing or unreadable (see _load)."""
        try:
            self._apply_state(self._read_state(backup))
        except (ValueError, OSError) as err:
            log.error("No readable backup of the state (%s): starting without devices, firmware files are kept", err)
            self.state_warning = (
                "The state file was unreadable and no backup could be loaded. The devices are found again by "
                "the next check; the files of the firmware store were read again from the disk (see the log)."
            )
            return
        self.state_warning = (
            "The state file was unreadable – the backup of the previous save was loaded. Check the devices again."
        )

    @staticmethod
    def _read_state(path: Path) -> dict[str, Any]:
        """Content of a state file; ValueError if it is not a usable state (so a
        damaged file is never taken for an empty device list or store registry), also for
        JSON nested too deeply. Numbers that are not finite are read as None (parse_json)."""
        data = parse_json(path.read_text(), finite=True)
        if not isinstance(data, dict):
            raise ValueError("state is not an object")
        for key in ("devices", "firmware"):
            value = data.get(key)
            if value is not None and not (isinstance(value, dict) and all(isinstance(v, dict) for v in value.values())):
                raise ValueError(f"state: {key} is not a map of objects")
        return data

    def _apply_state(self, data: dict[str, Any]) -> None:
        """Take over a state read by _read_state."""
        self.devices = data.get("devices") or {}
        if not self.resolve_host_names:  # switched off: no host name is kept or shown
            for dev in self.devices.values():
                if isinstance(dev, dict):
                    dev.pop("host_name", None)
        last_scan = data.get("last_scan")
        self.last_scan = int(last_scan) if usable_time(last_scan) else None
        last_full = data.get("last_full_check")
        self.last_full_check = int(last_full) if usable_time(last_full) else None
        self.last_check_failed = data.get("last_check_failed") is True
        self.firmware = data.get("firmware") or {}
        self.schedule = data["schedule"] if isinstance(data.get("schedule"), dict) else {}
        self.schedules = self._stored_schedules(data.get("schedules"))
        self.first_start_open = data.get("first_start_open") is True
        self.first_start_notified = data.get("first_start_notified") is True
        self.first_start_imported = self.first_start_open and data.get("first_start_imported") is True
        self.gen1_marking_due = data.get("gen1_imports_marked") is not True
        self.getting_started = data.get("getting_started") is True
        test = data.get("connection_test")
        self.connection_test = test if isinstance(test, dict) and isinstance(test.get("url"), str) else None
        served = data.get("last_download")
        self.last_download = served if valid_served(served) and "device" in served else None
        unknown = data.get("unknown_files")
        if isinstance(unknown, list):
            self.unknown_files = {str(n): 0 for n in unknown if isinstance(n, str)}
        others = data.get("others")
        self.others = [o for o in others if isinstance(o, dict)] if isinstance(others, list) else []
        listing = data.get("listing")
        if isinstance(listing, dict) and isinstance(listing.get("missing"), list):
            listed = listing.get("listed")
            self.listing = {
                # Only a whole number is taken over; anything else counts as 0
                "listed": listed if isinstance(listed, int) and not isinstance(listed, bool) and listed >= 0 else 0,
                "missing": [m for m in listing["missing"] if isinstance(m, dict)],
            }

    @staticmethod
    def _stored_schedules(stored: object) -> list[dict[str, Any]]:
        """Schedules of the state file; a damaged entry (e.g. edited by hand) is
        dropped with a warning instead of stopping the app at every start."""
        schedules: list[dict[str, Any]] = []
        for item in stored if isinstance(stored, list) else []:
            try:
                schedules.append(timetable.check_stored(item))
            except (ValueError, TypeError, KeyError) as err:
                name = item.get("name") if isinstance(item, dict) else None
                log.warning("Damaged schedule %s dropped from the state file: %s", plain(name, 64) or "?", err)
        return schedules[: timetable.MAX_SCHEDULES]

    @staticmethod
    def _remove_partial_downloads() -> None:
        """Delete temporary download files left behind by a crash or restart.
        They are never offered for installation (only <sha256>.<ext> names are)."""
        for path in data_paths.FW_DIR.glob(PART_PREFIX + "*"):
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)
                log.info("Removed incomplete download %s", path.name)

    def save(self) -> bool:
        """Write the state atomically and durably: temporary file, fsync, then the
        current state file becomes the backup (state.bak) and the temporary file the
        state file. A power failure therefore leaves a complete state file or, at
        worst, the backup of the save before (see _load).

        A write error (e.g. full disk) keeps the previous state file intact, is
        logged and shown in the UI – it must not abort a check or installation."""
        state_file = data_paths.STATE_FILE
        temp = state_file.with_suffix(".tmp")
        state = {
            "devices": self.devices,
            "last_scan": self.last_scan,
            "last_full_check": self.last_full_check,
            "last_check_failed": self.last_check_failed,
            "firmware": self.firmware,
            "schedule": self.schedule,
            "schedules": self.schedules,
            "first_start_open": self.first_start_open,
            "first_start_notified": self.first_start_notified,
            "first_start_imported": self.first_start_imported,
            "gen1_imports_marked": not self.gen1_marking_due,
            "getting_started": self.getting_started,
            "connection_test": self.connection_test,
            "last_download": self.last_download,
            "unknown_files": sorted(self.unknown_files),
            "others": self.others,
            "listing": self.listing,
        }
        try:
            with temp.open("w") as handle:
                handle.write(json.dumps(state, separators=(",", ":")))
                handle.flush()
                os.fsync(handle.fileno())
            # Only a state file this run read or wrote becomes the backup – never a
            # file that could not be read at start
            if self._state_file_valid and state_file.is_file():
                state_file.replace(state_file.with_suffix(".bak"))
            temp.replace(state_file)
            self._state_file_valid = True
            self._sync_directory(state_file.parent)
        except OSError as err:
            temp.unlink(missing_ok=True)
            # The state and the UI get the reason only (no path below /data); the log the whole error
            self.storage_error = clip(f"State could not be saved: {err.strerror or type(err).__name__}", 300)
            log.error("State could not be saved: %s", err)
            return False
        self.storage_error = None
        return True

    @staticmethod
    def _sync_directory(path: Path) -> None:
        """Make the renames of save durable (best effort: not every file system
        supports syncing a directory)."""
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    # -------------------------------------------------------------------------------------- Home Assistant

    async def _registry(self) -> list[dict[str, Any]]:
        """Device registry via the Core WebSocket API (through the Supervisor proxy).
        The registry of all integrations arrives as one message (REGISTRY_MAX). The
        answer is reused for up to HA_CACHE_S (see _ha_cached): the list is a copy, but
        its entries are shared – never change them."""
        return list(await self._ha_cached("devices", lambda: self._ha_list("config/device_registry/list")))

    async def _area_registry(self) -> list[Any]:
        """Area registry via the Core WebSocket API: [{"area_id", "name", …}]; reused
        like the device registry (see _registry)."""
        return list(await self._ha_cached("areas", lambda: self._ha_list("config/area_registry/list")))

    async def _battery_devices(self) -> set[str]:
        """HA device IDs with a battery sensor of the Shelly integration (see
        _read_battery_devices), reused for up to HA_CACHE_S (see _ha_cached). Empty if
        the request fails (no conclusion, logged; a failure is never reused)."""
        try:
            return set(await self._ha_cached("batteries", self._read_battery_devices))
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            log.warning("Entity registry of Home Assistant not available: %s", err or type(err).__name__)
            return set()

    async def _read_battery_devices(self) -> frozenset[str]:
        """HA device IDs with a battery sensor of the Shelly integration (entity
        registry: platform shelly, unique ID "<mac>-<component>-battery" – Gen1
        device_0, Gen2+ devicepower:0; Home Assistant removes it for externally
        powered devices; see battery_sensor). Home Assistant does not hand out the sleep period of its
        config entry over the API, so this sensor is the only hint of a battery
        device that never answered the app. Only this set is kept, not the entity
        registry; its other entries are dropped while the answer is read
        (HA_REQUEST_HOOKS). Raises like _ha_list."""
        entities = await self._ha_list("config/entity_registry/list")
        return frozenset(entity["device_id"] for entity in entities if battery_sensor(entity))

    async def _ha_setup_state(self) -> tuple[list[Any], list[Any]]:
        """Config entries of the Shelly integration (config_entries/get; ignored
        discoveries have source "ignore") and the flows in progress (discoveries
        not set up yet, config_entries/flow/progress) – for the Shellys Home
        Assistant knows but the app does not list. Only the full check asks for them,
        so they are never reused; inside its scope they use its connection. Raises
        like _ha_list."""
        entries = await self._ha_list("config_entries/get", domain="shelly")
        flows = await self._ha_list("config_entries/flow/progress")
        return entries, flows

    @contextlib.asynccontextmanager
    async def _ha_reads(self, fresh: bool = False) -> AsyncIterator[None]:
        """Scope of the Home Assistant part of one check: every list request inside it
        (_ha_list) uses one HaConnection, opened on the first request that is not
        answered from the cache – a scope whose answers are all reused opens none. At
        the end the socket is closed and the connection is finished. fresh: answers
        asked for before the scope started are not reused (full check, "Try again");
        what it reads refreshes the cache for the next single check. Ends before any
        device is contacted, so no socket is held during device access."""
        scope = HaConnection(self.session, self.token, time.monotonic() if fresh else None)
        reset = _HA_READS.set(scope)
        try:
            yield
        finally:
            _HA_READS.reset(reset)
            await scope.close()

    async def _ha_cached[T](self, key: str, read: Callable[[], Awaitable[T]]) -> T:
        """Answer of Home Assistant under key ("devices", "batteries", "areas"): the
        stored one while _ha_usable allows it, else read() (single flight: callers
        that ask while a read of the key runs wait for it and share its answer or its
        failure; a fresh scope does not take a read that started before it, and waits
        for it to end and then reads itself). A success is stored with the time its
        request started and dropped by a timer after HA_CACHE_S; a failure is never
        stored – it reaches only the callers waiting at that moment, and the answer
        stored before is dropped. A cancelled reader hands over to a waiting caller,
        which then reads itself; a cancelled waiter leaves the read running."""
        scope = _HA_READS.get()
        since = scope.since if scope is not None else None
        while True:
            cached = self._ha_cache.get(key)
            if cached is not None and _ha_usable(cached[0], since):
                return cast(T, cached[1])
            running = self._ha_reading.get(key)
            if running is None:
                break
            started, shared = running
            await asyncio.wait({shared})  # not cancelled with this caller
            if shared.cancelled() or (since is not None and started < since):
                continue  # its reader was cancelled, or it was asked for before this fresh scope
            return cast(T, shared.result())  # the answer, or the failure raised again
        started = time.monotonic()
        shared = asyncio.get_running_loop().create_future()
        self._ha_reading[key] = (started, shared)
        try:
            value = await read()
            self._ha_store(key, started, value)
            shared.set_result(value)
            return value
        except Exception as err:
            self._ha_forget(key)
            shared.set_exception(err)
            shared.exception()  # marked as retrieved: without waiters nothing is logged for it
            raise
        except BaseException:  # cancelled: a waiting caller reads itself
            shared.cancel()
            raise
        finally:
            # Dropped with the read: the failure (and its traceback) is held only while
            # callers wait for it
            del self._ha_reading[key]

    def _ha_store(self, key: str, started: float, value: object) -> None:
        """Keep an answer of Home Assistant (see _ha_cached) until HA_CACHE_S after its
        request started; the timer then frees it (the device registry may be large)."""
        self._ha_forget(key)
        self._ha_cache[key] = (started, value)
        delay = max(started + HA_CACHE_S - time.monotonic(), 0)
        self._ha_drop[key] = asyncio.get_running_loop().call_later(delay, self._ha_forget, key)

    def _ha_forget(self, key: str) -> None:
        """Drop the stored answer of key and stop its timer."""
        timer = self._ha_drop.pop(key, None)
        if timer is not None:
            timer.cancel()
        self._ha_cache.pop(key, None)

    async def _ha_list(self, request: str, **params: str) -> list[Any]:
        """Answer of one list request of the Core WebSocket API (device, entity or area
        registry, config entries, flows); params are added to the request; anything
        but a successful list answer is a ShellyError (see HaConnection). Inside a
        check's scope (_ha_reads) all requests share its connection; outside one the
        request gets a connection of its own."""
        scope = _HA_READS.get()
        if scope is not None:
            return await scope.request(request, **params)
        async with self._ha_reads():
            return await self._ha_list(request, **params)

    async def notify(self, title: str, message: str, notification_id: str) -> bool:
        """Persistent notification in Home Assistant. True if Home Assistant accepted
        it; errors are only logged."""
        try:
            async with self.session.post(
                f"{SUPERVISOR}/core/api/services/persistent_notification/create",
                headers=supervisor_headers(self.token),
                json={"title": title, "message": message, "notification_id": notification_id},
                timeout=SUPERVISOR_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
        except (TimeoutError, aiohttp.ClientError) as err:
            log.warning("Notification failed: %s", err)
            return False
        return True

    async def ha_version(self) -> str | None:
        """Version of Home Assistant (Core API /config), None if it cannot be read
        (only for "Details for a bug ticket")."""
        try:
            version = (await supervisor_get(self.session, self.token, "/core/api/config")).get("version")
        except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError) as err:
            log.warning("Version of Home Assistant not available: %s", err or type(err).__name__)
            return None
        return clip(version, 40) if isinstance(version, str) else None

    async def _supervisor_post(self, path: str, body: dict[str, Any] | None) -> None:
        """POST to the Supervisor API (only /addons/self/* is used); errors -> ShellyError."""
        try:
            async with self.session.post(
                f"{SUPERVISOR}{path}",
                headers=supervisor_headers(self.token),
                json=body,
                timeout=SUPERVISOR_TIMEOUT,
            ) as resp:
                if resp.status >= 400:
                    try:
                        detail = (await resp.json(content_type=None)).get("message")
                    except (ValueError, AttributeError):
                        detail = None
                    raise ShellyError(f"Supervisor rejected the request: {clip(detail or resp.status, 300)}")
        except (TimeoutError, aiohttp.ClientError) as err:
            raise ShellyError(f"Supervisor not reachable: {err or type(err).__name__}") from None

    async def app_page(self) -> str:
        """Path of this app's page in the Home Assistant frontend (Settings tab: link to
        the changelog). The slug is read once from the Supervisor (/addons/self/info,
        open to every app); while it is not available the list of apps is returned."""
        if self.app_slug is None:
            try:
                info = await supervisor_get(self.session, self.token, "/addons/self/info")
                slug = (info.get("data") or {}).get("slug")
            except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError) as err:
                log.warning("App info not available from the Supervisor: %s", err or type(err).__name__)
                return APP_LIST_PAGE
            if not isinstance(slug, str) or not APP_SLUG_RE.fullmatch(slug):
                log.warning("App info from the Supervisor has no valid slug")
                return APP_LIST_PAGE
            self.app_slug = slug
        return APP_PAGE.format(slug=self.app_slug)

    async def read_host_port(self) -> None:
        """Read the host port of the download server from the Supervisor (/addons/self/info,
        "network": {"8098/tcp": port or null}, open to every app). Sets host_port and
        host_port_known; a failure is logged and leaves the port unknown."""
        try:
            info = await supervisor_get(self.session, self.token, "/addons/self/info")
            network = (info.get("data") or {}).get("network")
        except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError) as err:
            log.warning("Host port not readable from the Supervisor: %s", err or type(err).__name__)
            self.host_port_known = False
            return
        port = network.get(DOWNLOAD_PORT_KEY, False) if isinstance(network, dict) else False
        if port is None or (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= MAX_PORT):
            self.host_port, self.host_port_known = port, True
        else:
            log.warning("Supervisor reports no valid host port for %s", DOWNLOAD_PORT_KEY)
            self.host_port_known = False

    def _host_port_change(self, value: object) -> int | None:
        """Validated new host port of the Settings tab; None if it equals the current one.
        ValueError if it is no port or the current port is unknown (Supervisor not read)."""
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PORT:
            raise ValueError(f"host_port: whole number between 1 and {MAX_PORT} expected")
        if not self.host_port_known:
            raise ValueError(
                "host_port: the current port could not be read from Home Assistant – change it in the "
                "Configuration tab of the app (Network)"
            )
        return None if value == self.host_port else value

    @staticmethod
    async def _check_port_free(port: int, url: str) -> None:
        """Refuse a new host port that is already in use on the Home Assistant host: Docker
        maps the port before the app starts, so a port in use would stop the app from
        starting. The host of the download base URL (the LAN address of Home Assistant) is
        asked for a TCP connection (closed at once, nothing sent); one that is accepted
        means another program listens there. Without a usable address nothing is checked: an
        address that breaks the rule of a save (app_options.download_base_problem, e.g. one
        stored by an older version or changed in the settings file) is not used; a host name
        is resolved first and checked only if all its addresses lie in the LAN
        (shelly_net.resolve_lan_address), so the check never reaches outside the LAN."""
        host = urlsplit(url).hostname if url and app_options.download_base_problem(url) is None else None
        if not host:
            log.warning("Host port %d not checked: no valid download base URL", port)
            return
        address = await resolve_lan_address(host)
        if address is None:
            log.warning("Host port %d not checked: %s is no address in the local network", port, plain(host, 100))
            return
        try:
            await port_open(address, port)
        except (TimeoutError, OSError):
            return  # refused or no answer: nothing listens on that port
        raise ValueError(f"host_port: port {port} is already in use on {plain(host, 100)} – choose another port")

    # ----------------------------------------------------------------------------------------- App options

    def options_view(self) -> dict[str, Any]:
        """App options for the Settings tab (secret only as set/not set)."""
        return app_options.public_view(self.options)

    async def save_options(self, changes: object, user: str | None = None) -> list[str]:
        """Validate and store in settings.json; the caller restarts the app unless only
        options of app_options.NO_RESTART changed (app_options.needs_restart).

        "host_port" is no option of settings.json: a new host port of the download server
        is set in Home Assistant (POST /addons/self/options {"network": …}, open to every
        app) and applies with the restart. The attempt is written to the activity log with
        the changed keys and values. Returns the list of changed keys (empty: nothing
        saved, no restart)."""
        port = None
        if isinstance(changes, dict) and "host_port" in changes:
            port = self._host_port_change(changes["host_port"])
            changes = {k: v for k, v in changes.items() if k != "host_port"}
        new, changed = app_options.merge(self.options, changes)
        if not changed and port is None:
            return []
        restart = port is not None or app_options.needs_restart(changed)
        # A restart would cancel running work; options without a restart can always be saved
        busy = self.busy or (f"Schedule “{self.schedule_running}” is running" if self.schedule_running else None)
        if busy and restart:
            raise ShellyError(f"Not possible – {busy}")
        diff = app_options.change_list(self.options, new, changed)
        if port is not None:
            await self._check_port_free(port, str(new.get("download_base_url") or ""))
            diff.append({"option": "host_port", "old": str(self.host_port or "off"), "new": str(port)})
            try:
                await self._supervisor_post("/addons/self/options", {"network": {DOWNLOAD_PORT_KEY: port}})
            except ShellyError as err:
                self.events.add("options", ok=False, changes=diff, user=user, error=str(err))
                raise
            self.host_port = port
            changed = [*changed, "host_port"]
        if new != self.options:
            try:
                app_options.write_settings(new)
            except OSError as err:
                error = f"Settings could not be stored: {err.strerror or type(err).__name__}"
                self.events.add("options", ok=False, changes=diff, user=user, error=error)
                raise ShellyError(error) from None
            self.settings_warning = None  # the stored set is complete and valid now
        log.info("App options changed by %s (%s)%s", user, ", ".join(changed), " – restarting" if restart else "")
        self.events.add("options", changes=diff, user=user)
        self.options = new
        self.options_saved(changed, user or "unknown")
        served = self.last_download is not None or any("served_ok" in d for d in self.devices.values())
        if {"download_base_url", "host_port"} & set(changed) and (self.connection_test is not None or served):
            # A test result or a recorded download never outlives a changed address or host port
            self.connection_test = None
            self.last_download = None
            for dev in self.devices.values():
                dev.pop("served_ok", None)
            self.save()
        return changed

    def options_saved(self, changed: list[str], user: str) -> None:  # noqa: ARG002 (user: for the layers above)
        """Saved options that need more than their new value (applied without a restart):
        the layers above extend it (switching the key storage of device backups off deletes
        the stored keys and pauses the schedules of device backups; switching the password
        storage of default configurations off deletes the stored passwords). A changed option of
        the sensors in Home Assistant wakes their loop (sensors_changed): written, changed or
        removed at once."""
        if {"ha_sensors", "ha_sensor_details"} & set(changed):
            self.sensors_changed.set()

    @property
    def download_base_issue(self) -> str | None:
        """Why installations are blocked by download_base_url, else None.

        "missing": not set (optional option without default). "not_private": an IP address
        outside the private networks, saved before the option refused it. "invalid": any other
        part of the rule of a save (app_options.download_base_problem: odd characters, bad host
        name, another scheme, an invalid port, user name or password, query or fragment). Both
        can only be corrected."""
        if not self.download_base:
            return "missing"
        problem = app_options.download_base_problem(self.download_base)
        if problem:
            return "not_private" if problem == app_options.DOWNLOAD_BASE_NOT_PRIVATE else "invalid"
        return None

    @property
    def download_base_shown(self) -> str | None:
        """The download base URL as the state, the start log line and the bug ticket text show
        it: without a user name or password (app_options.shown_base_url); None while unset.
        download_base itself stays the stored value (installations are blocked while it breaks
        the rule, see download_base_issue)."""
        return app_options.shown_base_url(self.download_base) if self.download_base else None

    async def restart_app(self) -> None:
        """Ask the Supervisor to restart this app so new options take effect."""
        await self._supervisor_post("/addons/self/restart", None)

    # ------------------------------------- Check slots (full check exclusive, single checks per device)

    @property
    def checking(self) -> bool:
        """True while the full check runs or has been reserved by a request (see
        reserve_check). Single-device checks: device_checks."""
        return self.lock.locked() or self.progress is not None

    def reserve_check(self, kind: str = "all", device_id: str | None = None) -> None:
        """Reserve a check synchronously, before the background task starts.

        Two quick requests (double tap, two browsers) can therefore never start the
        same check twice, and an approval arriving in between is refused.
        kind "all": only while nothing else runs (scan_blocker: no single-device check,
        installation, Reload Device Info, restore, store or backup import or run of a schedule). kind
        "device": not during the full check or a store or backup import, and not for a device that is
        being checked, installed, reloaded, restored or restarted from the app or whose settings
        are being written (setting_actions) – other devices
        may be checked or installed at the same time; while a schedule runs only
        single-device checks start. Raises ShellyError otherwise."""
        if kind != "device":
            code = self.scan_blocker()
            if code == BLOCK_CHECKING:
                raise ShellyError(f"Not possible – single-device checks running: {len(self.device_checks)}")
            if code == BLOCK_INSTALLING:
                raise ShellyError(f"Not possible – installations running: {len(self.installing)}")
            if code:
                raise ShellyError(self.block_text(code))
            self.progress = {"kind": kind, "total": 0, "done": 0, "errors": 0, "phase": "queued"}
            self.sensors_changed.set()  # busy in Home Assistant from now on
            return
        if self.first_start_open:
            raise ShellyError(FIRST_START_BLOCK)
        if self.checking:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_SCANNING])
        if self._import_storing:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_STORE_IMPORT])
        if device_id in self.reloading:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_RELOADING])
        if device_id in self.restoring:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_RESTORING])
        if device_id is None:
            raise ValueError("device_id required for a single-device check")
        if device_id not in self.devices:  # e.g. removed from the list while a request was on its way
            raise ShellyError("Unknown device")
        if device_id in self.device_checks:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_CHECKING])
        dev = self.devices.get(device_id, {})
        if device_id in self.installing or dev.get("status") == STATUS_INSTALLING:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_INSTALLING])
        if device_id in self.restarting:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_RESTARTING])
        if device_id in self.setting_actions:
            raise ShellyError(BLOCKER_TEXTS[BLOCK_SETTING])
        self.device_checks[device_id] = "queued"
        self.activity[device_id] = ACTIVITY_WAITING
        self.keep_section(device_id)
        self.sensors_changed.set()  # busy in Home Assistant from now on

    def scan_blocker(self) -> str | None:
        """Why a full check ("Check now") cannot start now (BLOCK_* code), else None – the
        rule of the button and of reserve_check: the first-start question, a running check, a
        schedule run, a store or backup import storing its files, Reload Device Info, a restore,
        single-device checks, installations."""
        if self.first_start_open:
            return BLOCK_FIRST_START
        if self.checking:
            return BLOCK_SCANNING
        if self.schedule_running is not None:
            return BLOCK_SCHEDULE
        if self._import_storing:
            return BLOCK_STORE_IMPORT
        if self.reloading:
            return BLOCK_RELOADING
        if self.restoring:
            return BLOCK_RESTORING
        if self.device_checks:
            return BLOCK_CHECKING
        if self.installing:
            return BLOCK_INSTALLING
        return None

    def block_text(self, code: str) -> str:
        """Refusal text of an app-wide BLOCK_* code (BLOCKER_TEXTS; a schedule run names the schedule)."""
        if code == BLOCK_FIRST_START:
            return FIRST_START_BLOCK
        if code == BLOCK_SCHEDULE:
            return f"Schedule “{self.schedule_running}” is running – please try again afterwards"
        return BLOCKER_TEXTS[code]

    def keep_section(self, device_id: str) -> None:
        """A check of the device starts: a device in the updates, recently updated or beta
        section stays there until its check ends (the check resets the markers that put it
        there: "updated", a failed installation, the stored fallback, the beta mark); the
        result decides afterwards."""
        section = section_of(self.devices.get(device_id, {}))
        if section in (SECTION_UPDATES, SECTION_UPDATED, SECTION_BETA):
            self.kept_sections[device_id] = section

    def shown_section(self, device_id: str) -> str:
        """Section of the device list for the UI: section_of, but a device kept by
        keep_section stays in its section while it is checked (removed and ignored
        devices still go to their own section)."""
        section = section_of(self.devices[device_id])
        if section in (SECTION_REMOVED, SECTION_IGNORED):
            return section
        return self.kept_sections.get(device_id, section)

    def device_busy(self, device_id: str) -> str | None:
        """Work running on this device that leaves no room for another (BLOCK_* code),
        else None: an installation, a check of the device (queued, or its turn in the
        full check: Shelly update server, download), Reload Device Info, a restore, a
        restart from the app (Manager.restarting), a write of its settings (setting_actions).
        A device that only waits for its turn in the full check is not busy itself."""
        dev = self.devices.get(device_id, {})
        activity = self.activity.get(device_id)
        if device_id in self.installing or dev.get("status") == STATUS_INSTALLING:
            return BLOCK_INSTALLING
        if device_id in self.device_checks or activity in (ACTIVITY_CHECKING, ACTIVITY_SERVER, ACTIVITY_DOWNLOADING):
            return BLOCK_CHECKING
        if device_id in self.reloading:
            return BLOCK_RELOADING
        if device_id in self.restoring:
            return BLOCK_RESTORING
        if device_id in self.restarting:
            return BLOCK_RESTARTING
        if device_id in self.setting_actions:
            return BLOCK_SETTING
        return None

    def health_blocker(self, device_id: str) -> str | None:
        """Why a run for multiple devices sends no request to the device after its last check
        (HEALTH_BLOCK_* code), else None: a battery device asleep (status STATUS_ASLEEP), a device
        not reachable (marker unreachable), another error of the device itself (status STATUS_ERROR
        with the marker device_failed: set by the check when the device part failed, see
        Checks._attempt_check; an error of the Shelly update server, of the offer or of its file,
        or a failed installation, leaves the device selectable) – checked in this order. A device
        unknown now has none."""
        dev = self.devices.get(device_id, {})
        status = dev.get("status")
        if status == STATUS_ASLEEP:
            return HEALTH_BLOCK_ASLEEP
        if dev.get("unreachable") is True:
            return HEALTH_BLOCK_UNREACHABLE
        if status == STATUS_ERROR and dev.get("device_failed") is True:
            return HEALTH_BLOCK_ERROR
        return None

    async def restart_end(self, device_id: str) -> None:
        """Wait until a restart of the device from the app has ended (restarting, ended by
        Installs.watch_restart, here at most RESTART_END_S): a check reaches the device only then.
        The hold of a running certificate job (cert_job) is waited for without that cap: the job
        always ends it and its own time limits bound it, and it may last longer than
        RESTART_END_S (identity, upload, restart, the wait for the certificate)."""
        ended = self.restarting.get(device_id)
        if ended is not None:
            job = self.cert_job
            limit = None if job is not None and job["id"] == device_id and not job["finished"] else RESTART_END_S
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ended.wait(), limit)

    async def settings_end(self, device_id: str) -> None:
        """Wait until no write of the settings of the device runs (setting_actions): the full
        check reads the device only then. No limit: every write ends, its requests have limits."""
        while device_id in self.setting_actions:
            await self._settings_ended.setdefault(device_id, asyncio.Event()).wait()

    def edit_blocker(self, device_id: str) -> str | None:
        """Why the settings of the device cannot be read or changed now (BLOCK_* code;
        also restart, Wi-Fi signal, password, backup and default configuration): device_busy,
        the device was never reached (no address or generation), or a check found another
        Shelly at its address (BLOCK_OTHER_SHELLY, other_shelly_found: no request goes there,
        so no stored credentials either, until a check or Reload Device Info finds the device
        itself again – a later result without an answer of the device, e.g. not reachable,
        keeps it). None: possible."""
        busy = self.device_busy(device_id)
        if busy:
            return busy
        dev = self.devices.get(device_id, {})
        if not (dev.get("origin") and dev.get("gen")):
            return BLOCK_NOT_CHECKED
        if other_shelly_found(dev):
            return BLOCK_OTHER_SHELLY
        return None

    def menu_blocker(self, device_id: str) -> str | None:
        """Why the device's own work (check, Reload Device Info, Offer update now, Remove
        from list) cannot start now: the full check runs, or device_busy."""
        return BLOCK_SCANNING if self.checking else self.device_busy(device_id)

    def _reserved(self, kind: str, device_id: str | None = None) -> bool:
        """True if exactly this check was reserved and has not started yet."""
        if kind == "device":
            return device_id is not None and self.device_checks.get(device_id) == "queued"
        p = self.progress
        return not self.lock.locked() and p is not None and p.get("kind") == kind and p.get("phase") == "queued"

    @property
    def busy(self) -> str | None:
        """Text of the busy state while a check, installations, reloading or a restore is
        running (the full check button follows scan_blocker). It is not shown
        under the page title: the rows, the progress line and the dialogs show what runs.
        A schedule run is not named here: the Schedules tab shows it under "Last run",
        the UI blocks the button by schedule_running."""
        if self.checking:
            return "Check in progress"
        parts = []
        if self.device_checks:
            names = [str(self.devices.get(i, {}).get("name") or "device") for i in self.device_checks]
            parts.append(f"Checking {names[0]}" if len(names) == 1 else f"Checking {len(names)} devices")
        if self.installing:
            parts.append(f"Installations running: {len(self.installing)}")
        if self.reloading:
            parts.append("Reloading device info")
        if self.restoring:
            parts.append("Restoring a backup")
        return " · ".join(parts) or None

    def _progress(self) -> dict[str, Any]:
        """Progress of the running full check; set by reserve_check before it starts."""
        if self.progress is None:
            raise ShellyError("No check reserved")
        return self.progress

    def _end_check(self) -> None:
        """Clear the memory-only state of a finished or cancelled full check."""
        self.activity.clear()
        self.kept_sections.clear()
        self.progress = None
        self._scan_user = None
        self._release_check_state()

    def _end_device_check(self, device_id: str) -> None:
        """Clear the state of a finished or cancelled single-device check."""
        self.device_checks.pop(device_id, None)
        self.activity.pop(device_id, None)
        self.kept_sections.pop(device_id, None)
        self._check_users.pop(device_id, None)
        self._release_check_state()

    def _release_check_state(self) -> None:
        """Shared caches of the running checks end with the last of them (called
        after progress was cleared, so a full check ending inside its lock counts as
        finished)."""
        if self.progress is not None or self.device_checks:
            return
        self._verifying.clear()
        self._fresh.clear()
        if self._header_check is not None and not self._header_check.done():
            self._header_check.cancel()
        self._header_check = None

    # ---------------------------------------------------------------------------------- Device credentials

    def _auth(self, device_id: str, dev: Device) -> DeviceAuth | None:
        """Stored credentials of a device, else None (there is no shared password)."""
        return self.credentials.auth_for(device_id, dev.get("gen") or 1)

    def _auth_for(self, device_id: str) -> Callable[[int], DeviceAuth | None]:
        """Credentials lookup by generation, for requests that detect the generation."""
        return lambda gen: self.credentials.auth_for(device_id, gen)
