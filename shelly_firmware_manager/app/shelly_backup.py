"""Backups of device settings on the device side: read what a backup holds, compare a
backup with the device and write it back.

Gen2+ (RPC): the configuration of all components (Shelly.GetConfig), the scripts with
their code, the schedules and the webhooks of the device. Gen1 (HTTP): /settings and
the actions (/settings/actions, where the device offers them).

Never part of a backup: passwords and keys the device keeps in their own fields (a
Shelly does not give out its Wi-Fi, device and MQTT password; fields named like one,
SECRET_KEYS, are removed from what was read), the key-value store, and the script Home
Assistant maintains for its Bluetooth proxy. Script code, webhook URLs (Gen2+) and
action URLs (Gen1) are kept as they are: a token or a user:password@ written into them
is part of the backup (encrypted) and of the list of differences of a restore.

A backup is restored in parts (PARTS): each chosen part is made equal to the backup –
what differs is written, and scripts, schedules and webhooks that exist only on the
device are removed. The network settings are a part of their own that is never written
unless it is named. Afterwards the device is read again: a part counts as applied only
as far as the device then reports the values of the backup.

A device backup (native, Gen2+ firmware 2.2.0 and later) is the device's own complete
backup: created with encryption always (the device makes the key and returns it once),
written while the device restarts, downloaded and uploaded in blocks and restored as a
whole (the device erases its file system). An archive that is not encrypted is refused
everywhere (native_encrypted; native_refused logs the names of its entries).

A default configuration (same firmware and detection) is a copy of the whole current setup
that the device keeps itself: a factory reset restores it. It is set with its own password
while the device restarts and removed without a restart (default_config_create / _clear);
the password goes to the device only.

compare, digest, summary, native_encrypted and native_entries are pure; everything else talks to one
device (Target) with the limits and the error handling of the shelly module.
"""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import re
import time
import zipfile
import zlib
from collections.abc import AsyncIterator, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import aiohttp
import shelly
from shelly import (
    BLE_PROXY_SCRIPT,
    AuthBlockedError,
    AuthError,
    CertificateChangedError,
    CertificateUntrustedError,
    DeviceAuth,
    DeviceError,
    RejectedError,
    ShellyError,
    UnsupportedError,
    clip,
    error_text,
    plain,
)

# Errors that stop a restore at once instead of counting as "no answer": a refused password
# and a certificate that needs the user's review (the device answers, but must not be trusted)
STOP_ERRORS = (AuthError, CertificateUntrustedError, CertificateChangedError)

log = logging.getLogger("sfm.backups")

PART_SETTINGS = "settings"
PART_SCRIPTS = "scripts"
PART_SCHEDULES = "schedules"
PART_WEBHOOKS = "webhooks"
PART_ACTIONS = "actions"
PART_NETWORK = "network"

# Parts of a backup in the order they are written (the network settings last: after
# them the device may no longer answer at its address)
GEN2_PARTS = (PART_SETTINGS, PART_SCRIPTS, PART_SCHEDULES, PART_WEBHOOKS, PART_NETWORK)
GEN1_PARTS = (PART_SETTINGS, PART_ACTIONS, PART_NETWORK)

# Steps of a restore besides the parts (see restore)
STEP_RESTART = "restart"
STEP_VERIFY = "verify"

# Keys whose values are removed from everything read from a device (never stored, never shown)
SECRET_KEYS = frozenset({"pass", "password", "key", "ha1", "pin_code"})

# Gen2+ components of the part "network"
GEN2_NETWORK = frozenset({"wifi", "eth"})

# Names (SSID) of the Wi-Fi networks a device connects to. A restore that writes another
# name cannot write its password (no part of a backup): the dialog warns about it.
GEN2_WIFI_NAMES = frozenset({("wifi", "sta", "ssid"), ("wifi", "sta1", "ssid")})
GEN1_WIFI_NAMES = frozenset({("wifi_sta", "ssid"), ("wifi_sta1", "ssid")})

# Gen2+ values that are no settings: never compared and never written
GEN2_IGNORED = frozenset({("sys", "cfg_rev"), ("sys", "device", "mac"), ("sys", "device", "fw_id")})

# Gen2+ settings SetConfig cannot write: a difference is named, not restored
GEN2_FIXED = frozenset({("sys", "device", "profile")})

# Spelling of the Gen2+ namespaces whose name is not the capitalised component key
NAMESPACES = {
    "ble": "BLE", "bthome": "BTHome", "bthomedevice": "BTHomeDevice", "bthomesensor": "BTHomeSensor",
    "cct": "CCT", "devicepower": "DevicePower", "em": "EM", "em1": "EM1", "ht_ui": "HT_UI", "knx": "KNX",
    "mqtt": "MQTT", "plugs_ui": "PLUGS_UI", "pm1": "PM1", "rgb": "RGB", "rgbw": "RGBW", "ui": "UI",
    "wd_ui": "WD_UI", "wifi": "WiFi", "ws": "WS",
}  # fmt: skip

# Gen1 /settings: top-level entries that are no settings of a backup (identity, state,
# the access point and the login, which are never restored; the actions are read apart)
GEN1_IGNORED = frozenset(
    {"device", "login", "wifi_ap", "fw", "build_info", "hwinfo", "time", "unixtime", "actions", "pin_code"}
)

# Gen1 /settings: keys that report a state, not a setting (anywhere in the answer) …
GEN1_STATE = frozenset({
    "ison", "has_timer", "timer_started", "timer_duration", "timer_remaining", "overpower", "overtemperature",
    "is_valid", "source", "connected", "current_pos", "last_direction", "calibrating", "positioning",
    "safety_switch", "stop_reason",
})  # fmt: skip

# … and those that do so only inside the named list of channels
GEN1_CHANNEL_STATE = {
    "rollers": frozenset({"state", "power"}),
    "lights": frozenset({"red", "green", "blue", "white", "gain", "temp", "brightness", "effect"}),
}

# Gen1 settings no endpoint writes: a difference is named, not restored
GEN1_FIXED = frozenset({("mode",)})

# Gen1 part "network": the two Wi-Fi client configurations
GEN1_NETWORK = frozenset({"wifi_sta", "wifi_sta1"})

# Gen1 lists of channels in /settings -> name of their endpoint /settings/<name>/<index>
GEN1_CHANNELS = {
    "relays": "relay", "lights": "light", "rollers": "roller", "inputs": "input", "emeters": "emeter",
    "meters": "meter", "thermostats": "thermostat", "ext_temperature": "ext_temperature",
    "ext_humidity": "ext_humidity", "ext_switch": "ext_switch",
}  # fmt: skip

# Gen1 parameters of /settings whose name is not the path joined with "_"
GEN1_PARAMS: dict[tuple[str, ...], str] = {("coiot", "enabled"): "coiot_enable"}

SCRIPT_READS = 512  # most Script.GetCode requests for one script

MAX_SCRIPT = 256 * 1024  # bytes; a script that reports more is refused

# Upper limits of what one backup reads from a device; far above what a Shelly holds (it
# keeps at most about 10 scripts, 20 schedules and 20 webhooks and some 100 KB of code), so
# a device that reports more is refused rather than filling the memory of the app
MAX_SCRIPTS = 50  # scripts of one device
MAX_SCHEDULES = 200  # schedules of one device
MAX_WEBHOOKS = 200  # webhooks of one device
MAX_CODE = 2 * 1024 * 1024  # bytes; code of all scripts of one device together

# Refusals of a device beyond these limits (key: the list of _listed; size: in KB)
TOO_MANY_LISTED = "The device lists more {key} than a backup holds (at most {limit})"
SCRIPT_TOO_LARGE = "A script on the device is larger than a backup holds ({size} KB)"
SCRIPTS_TOO_LARGE = "The scripts on the device are larger than a backup holds ({size} KB)"

PUT_CHUNK = 1024  # bytes of code per Script.PutCode request

SHOW_LIMIT = 120  # characters of a value in the list of differences

RESTART_FIRST_S = 5  # wait before the first request to a device that was told to restart

RESTART_POLL_S = 3  # pause between the requests while it restarts

RESTART_WAIT_S = 120  # longest wait for a restarted device

# Longest time a restore of an app backup may take to read the device and write the chosen
# parts, and again for the restart and the reading afterwards: far above a slow device (each
# request has its own time limit, but their number depends on the backup)
RESTORE_S = 600

# A restore beyond RESTORE_S: before anything was written, while it writes (the rest is not
# written, what was written is read back) and while the result is read (nothing confirmed)
RESTORE_SLOW_READ = "The device could not be read within 10 minutes – nothing was restored"
RESTORE_SLOW_WRITE = "The device did not take the settings within 10 minutes – the restore was stopped"
RESTORE_SLOW_VERIFY = "The device could not be read again within 10 minutes"

Row = dict[str, Any]

# What a row of differences shows (the rest of a row is the instruction for writing it)
ROW_FIELDS = ("key", "state", "device", "backup", "device_lines", "backup_lines", "autostart", "wifi_name")


@dataclass(frozen=True)
class Target:
    """One device as the functions here reach it."""

    session: aiohttp.ClientSession
    gen: int
    origin: str
    auth: DeviceAuth | None

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Gen2+ RPC call."""
        return await shelly.device_rpc(self.session, self.origin, method, params, self.auth)

    async def get(self, path: str, params: Sequence[tuple[str, str]] | None = None) -> dict[str, Any]:
        """Gen1 request (settings are written with query parameters)."""
        return await shelly.device_get(self.session, self.origin, path, self.auth, params)


# --------------------------------------------------------------------------------------------- Reading


def _without_secrets(value: Any) -> Any:
    """The value without any entry named like a password or key."""
    if isinstance(value, dict):
        return {k: _without_secrets(v) for k, v in value.items() if k not in SECRET_KEYS}
    if isinstance(value, list):
        return [_without_secrets(v) for v in value]
    return value


def _is_id(value: object) -> bool:
    """True for the ID of a script, schedule or webhook."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


async def _listed(target: Target, method: str, key: str, limit: int) -> list[dict[str, Any]]:
    """Entries of a Gen2+ list (scripts, schedules, webhooks); empty if the device
    does not offer the component. ShellyError if it lists more than limit entries."""
    try:
        answer = await target.rpc(method)
    except UnsupportedError:
        return []
    rows = answer.get(key)
    if isinstance(rows, list) and len(rows) > limit:
        raise ShellyError(TOO_MANY_LISTED.format(key=key, limit=limit))
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def _script_code(target: Target, script_id: int) -> str:
    """Code of one script, read in the parts the device delivers; ShellyError if it is
    larger than MAX_SCRIPT (also when the last part goes beyond it)."""
    parts: list[str] = []
    offset = 0
    for _ in range(SCRIPT_READS):
        answer = await target.rpc("Script.GetCode", {"id": script_id, "offset": offset})
        data, left = answer.get("data"), answer.get("left")
        if not isinstance(data, str) or not isinstance(left, int) or isinstance(left, bool):
            raise ShellyError("Invalid response from the device (script code)")
        if left > 0:
            # The offset counts bytes: a character cut by the end of this part arrives
            # as a replacement character and is read again, complete, with the next part
            data = data.rstrip("�")
        size = len(data.encode("utf-8", "surrogatepass"))
        parts.append(data)
        offset += size
        if offset + max(left, 0) > MAX_SCRIPT:
            raise ShellyError(SCRIPT_TOO_LARGE.format(size=MAX_SCRIPT // 1024))
        if left <= 0:
            return "".join(parts)
        if not size:
            break
    raise ShellyError("The code of a script could not be read completely")


async def read(target: Target) -> dict[str, Any]:
    """Everything a backup of this device holds (see the module text), without
    secrets. Gen2+: {"config", "scripts", "schedules", "webhooks"}; Gen1: {"settings",
    "actions"} – actions None if the device does not let them be read. Raises like
    every device request (ShellyError, TimeoutError, aiohttp.ClientError)."""
    if target.gen >= 2:
        config = _without_secrets(await target.rpc("Shelly.GetConfig"))
        if not config:
            raise ShellyError("The device reported no settings")
        scripts = []
        code_size = 0
        for row in await _listed(target, "Script.List", "scripts", MAX_SCRIPTS):
            if row.get("name") == BLE_PROXY_SCRIPT or not _is_id(row.get("id")):
                continue  # the Bluetooth proxy script belongs to Home Assistant, which writes it again itself
            code = await _script_code(target, row["id"])
            code_size += len(code.encode("utf-8", "surrogatepass"))
            if code_size > MAX_CODE:
                raise ShellyError(SCRIPTS_TOO_LARGE.format(size=MAX_CODE // 1024))
            scripts.append(
                {
                    "id": row["id"],
                    "name": str(row.get("name") or ""),
                    "enable": row.get("enable") is True,
                    "running": row.get("running") is True,
                    "code": code,
                }
            )
        return {
            "config": config,
            "scripts": scripts,
            "schedules": await _listed(target, "Schedule.List", "jobs", MAX_SCHEDULES),
            "webhooks": await _listed(target, "Webhook.List", "hooks", MAX_WEBHOOKS),
        }
    settings = _without_secrets(await target.get("/settings"))
    actions: dict[str, Any] | None
    try:
        answer = await target.get("/settings/actions")
        actions = answer["actions"] if isinstance(answer.get("actions"), dict) else None
    except STOP_ERRORS:
        raise
    except ShellyError:  # also: the device has no such endpoint
        actions = None
    return {"settings": settings, "actions": actions}


# ------------------------------------------------------------------------------------------- Comparing


def _gen1_settings(value: Any, path: tuple[str, ...] = ()) -> Any:
    """Gen1 /settings reduced to the settings a backup compares (see GEN1_*)."""
    if isinstance(value, dict):
        state = GEN1_STATE | GEN1_CHANNEL_STATE.get(path[0] if path else "", frozenset())
        return {
            k: _gen1_settings(v, (*path, str(k)))
            for k, v in value.items()
            if k not in state and not (not path and k in GEN1_IGNORED)
        }
    if isinstance(value, list):
        return [_gen1_settings(v, (*path, str(i))) for i, v in enumerate(value)]
    return value


def _gen1_actions(actions: object) -> dict[tuple[str, int], dict[str, Any]]:
    """Gen1 actions by (name, index): {"enabled", "urls"}."""
    found: dict[tuple[str, int], dict[str, Any]] = {}
    for name, entries in actions.items() if isinstance(actions, dict) else ():
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and _is_id(entry.get("index")):
                urls = entry.get("urls")
                found[(str(name), entry["index"])] = {
                    "enabled": entry.get("enabled") is True,
                    "urls": [str(u) for u in urls if u] if isinstance(urls, list) else [],
                }
    return found


def _script_content(script: dict[str, Any]) -> tuple[str, bool, str]:
    """What makes two scripts the same: name, start at boot and code."""
    return str(script.get("name") or ""), script.get("enable") is True, str(script.get("code") or "")


def _comparable(gen: int, data: dict[str, Any]) -> Any:
    """The content of a backup without what changes by itself (revision counters,
    firmware ID, states): two backups with the same result hold the same settings."""
    if gen >= 2:
        config = json.loads(json.dumps(data.get("config") or {}))
        for path in GEN2_IGNORED:
            node = config
            for key in path[:-1]:
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, dict):
                node.pop(path[-1], None)
        return [
            config,
            [[s.get("id"), *_script_content(s)] for s in data.get("scripts") or []],
            data.get("schedules") or [],
            data.get("webhooks") or [],
        ]
    actions = data.get("actions")
    listed = sorted((name, index, a["enabled"], a["urls"]) for (name, index), a in _gen1_actions(actions).items())
    return [_gen1_settings(data.get("settings") or {}), None if actions is None else listed]


def digest(gen: int, data: dict[str, Any]) -> str:
    """SHA-256 over the settings of a backup (see _comparable): equal for two backups
    between which nothing was changed on the device."""
    text = json.dumps(_comparable(gen, data), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def summary(gen: int, data: dict[str, Any]) -> dict[str, Any]:
    """What a backup contains, for the lists: Gen2+ {"settings", "scripts",
    "schedules", "webhooks"}, Gen1 {"settings", "actions"} plus "partial" if the
    actions could not be read."""
    if gen >= 2:
        return {"settings": True, **{k: len(data.get(k) or []) for k in (PART_SCRIPTS, PART_SCHEDULES, PART_WEBHOOKS)}}
    parts: dict[str, Any] = {
        "settings": True,
        "actions": sum(1 for a in _gen1_actions(data.get("actions")).values() if a["urls"]),
    }
    if data.get("actions") is None:
        parts["partial"] = True
    return parts


def well_formed(gen: int, data: dict[str, Any]) -> bool:
    """True if the content of an app backup has the shape read gives it, as far as the
    comparison and the restore rely on it (a backup from outside can hold anything).
    Gen2+: "config" an object; "scripts", "schedules" and "webhooks" lists of objects
    within MAX_SCRIPTS, MAX_SCHEDULES and MAX_WEBHOOKS (missing or null: none); every
    script with an ID, its name and its code (if any) as text. Gen1: "settings" an object,
    "actions" an object or null."""
    if gen < 2:
        return isinstance(data.get("settings"), dict) and (
            data.get("actions") is None or isinstance(data.get("actions"), dict)
        )
    if not isinstance(data.get("config"), dict):
        return False
    for key, limit in ((PART_SCRIPTS, MAX_SCRIPTS), (PART_SCHEDULES, MAX_SCHEDULES), (PART_WEBHOOKS, MAX_WEBHOOKS)):
        rows = data.get(key)
        if rows is not None and (
            not isinstance(rows, list) or len(rows) > limit or not all(isinstance(row, dict) for row in rows)
        ):
            return False
    return all(
        _is_id(script.get("id")) and isinstance(script.get("name"), str) and isinstance(script.get("code", ""), str)
        for script in data.get(PART_SCRIPTS) or []
    )


def _leaves(value: Any, into_lists: bool, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    """(path, value) of every setting below value. A list is one value – except
    (into_lists, Gen1) a list of objects, which is walked by index."""
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _leaves(item, into_lists, (*path, str(key)))
    elif into_lists and isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        for index, item in enumerate(value):
            yield from _leaves(item, into_lists, (*path, str(index)))
    else:
        yield path, value


def _dig(value: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    """(known, value) of a setting on the device. A setting below an empty value
    (null where the backup holds an object) is known and empty."""
    for key in path:
        if value is None:
            return True, None
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return False, None
    return True, value


def _show(value: object) -> str:
    """A value as the list of differences shows it."""
    if value is None or value == "":
        return "–"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return clip(value, SHOW_LIMIT)
    return clip(json.dumps(value, separators=(", ", ": "), ensure_ascii=False), SHOW_LIMIT)


def _holder(path: tuple[str, ...], gen: int) -> tuple[str, ...]:
    """Path of the object that holds a setting: the component for Gen2+ ("ble" for
    ble.observer.enable, so a removed sub-object counts as well; () for a value outside a
    component); for Gen1 the channel entry ("relays", "0") of a channel list, else () –
    /settings itself, so an object the firmware dropped from /settings counts as removed
    as well."""
    if gen < 2:
        return path[:2] if len(path) >= 3 and path[0] in GEN1_CHANNELS and path[1].isdigit() else ()
    return path[:1] if len(path) >= 2 else ()


def _label(path: tuple[str, ...], gen: int) -> str:
    """Name of a setting with Shelly's own keys: "switch:0 · initial_state" (Gen2+:
    component, then the path inside it), "relays.0 · default_state" (Gen1)."""
    if len(path) < 2:
        return ".".join(path)
    if gen >= 2:
        return f"{path[0]} · {'.'.join(path[1:])}"
    return f"{'.'.join(path[:-1])} · {path[-1]}"


def _setting_rows(gen: int, backup: Any, device: Any) -> dict[str, dict[str, list[Row]]]:
    """Differences of the settings, split into the parts "settings" and "network"."""
    parts: dict[str, dict[str, list[Row]]] = {
        part: {"rows": [], "skipped": []} for part in (PART_SETTINGS, PART_NETWORK)
    }
    network, fixed = (GEN2_NETWORK, GEN2_FIXED) if gen >= 2 else (GEN1_NETWORK, GEN1_FIXED)
    wifi_names = GEN2_WIFI_NAMES if gen >= 2 else GEN1_WIFI_NAMES
    for path, wanted in _leaves(backup, gen < 2):
        if gen >= 2 and (
            len(path) < 2 or path in GEN2_IGNORED or path[0].startswith("script:") or path[-1] in ("id", "is_open")
        ):
            continue  # no setting, or part of "scripts"; is_open follows from the password, which is no part
        part = parts[PART_NETWORK if path[0] in network else PART_SETTINGS]
        known, current = _dig(device, path)
        key = _label(path, gen)
        if not known:
            part["skipped"].append({"key": key, "reason": "unknown"})
        elif current != wanted:
            if path in fixed:
                part["skipped"].append({"key": key, "reason": "fixed"})
            else:
                shown = {"device": _show(current), "backup": _show(wanted)}
                row: Row = {"key": key, **shown, "path": path, "value": wanted}
                if path in wifi_names and isinstance(wanted, str) and wanted:
                    row["wifi_name"] = True  # the backup names another Wi-Fi network
                part["rows"].append(row)
    return parts


def _pairs(
    backup: list[dict[str, Any]],
    device: list[dict[str, Any]],
    same: Callable[[dict[str, Any], dict[str, Any]], bool],
    ident: Callable[[dict[str, Any]], object],
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Match the entries of a list in the backup with those on the device: first the
    ones with the same content, then the ones with the same identity (they changed).
    Returns (changed pairs (backup, device), only in the backup, only on the device)."""
    left = list(device)
    open_entries: list[dict[str, Any]] = []
    for entry in backup:
        match = next((i for i, d in enumerate(left) if same(entry, d)), None)
        if match is None:
            open_entries.append(entry)
        else:
            left.pop(match)
    changed: list[tuple[dict[str, Any], dict[str, Any]]] = []
    missing: list[dict[str, Any]] = []
    for entry in open_entries:
        match = next((i for i, d in enumerate(left) if ident(d) is not None and ident(d) == ident(entry)), None)
        if match is None:
            missing.append(entry)
        else:
            changed.append((entry, left.pop(match)))
    return changed, missing, left


def _same_entry(entry: dict[str, Any], current: dict[str, Any]) -> bool:
    """True if the device holds a schedule or webhook as the backup does (its ID
    aside; a field the firmware of the backup did not know yet does not count)."""
    return all(current.get(k) == v for k, v in entry.items() if k != "id")


def _lines(script: dict[str, Any]) -> int:
    """Number of lines of a script."""
    code = str(script.get("code") or "")
    return code.count("\n") + 1 if code else 0


def _script_rows(backup: list[dict[str, Any]], device: list[dict[str, Any]]) -> list[Row]:
    """Differences of the scripts, by name."""
    changed, missing, extra = _pairs(
        backup, device, lambda a, b: _script_content(a) == _script_content(b), lambda s: s.get("name")
    )
    rows: list[Row] = [
        {
            "key": entry["name"], "state": "changed", "device_lines": _lines(current),
            "backup_lines": _lines(entry), "autostart": entry.get("enable") is True, "item": entry,
            "id": current["id"], "code": entry.get("code") != current.get("code"),
        }
        for entry, current in changed
    ]  # fmt: skip
    rows += [
        {
            "key": entry["name"], "state": "missing", "backup_lines": _lines(entry),
            "autostart": entry.get("enable") is True, "item": entry, "id": None, "code": True,
        }
        for entry in missing
    ]  # fmt: skip
    rows += [
        {"key": current["name"], "state": "extra", "device_lines": _lines(current), "id": current["id"]}
        for current in extra
    ]
    return rows


def _schedule_text(job: dict[str, Any]) -> str:
    """One schedule of a device in a line: what it calls (and that it is off)."""
    calls = job.get("calls")
    named = [clip(c.get("method"), 40) for c in calls if isinstance(c, dict)] if isinstance(calls, list) else []
    methods = ", ".join(named) or "–"
    return methods if job.get("enable") is not False else f"{methods} (off)"


def _webhook_text(hook: dict[str, Any]) -> str:
    """One webhook in a line: its event and component (and that it is off)."""
    text = clip(hook.get("event"), 60) or "–"
    if _is_id(hook.get("cid")):
        text += f" · {hook['cid']}"
    return text if hook.get("enable") is not False else f"{text} (off)"


def _list_rows(
    backup: list[dict[str, Any]],
    device: list[dict[str, Any]],
    name: Callable[[dict[str, Any]], str],
    text: Callable[[dict[str, Any]], str],
) -> list[Row]:
    """Differences of the schedules or webhooks."""
    changed, missing, extra = _pairs(backup, device, _same_entry, lambda e: e.get("id"))
    rows: list[Row] = [
        {
            "key": name(entry), "state": "changed", "device": text(current), "backup": text(entry),
            "item": entry, "id": current.get("id"),
        }
        for entry, current in changed
    ]  # fmt: skip
    rows += [{"key": name(entry), "state": "missing", "backup": text(entry), "item": entry} for entry in missing]
    rows += [
        {"key": name(current), "state": "extra", "device": text(current), "id": current["id"]}
        for current in extra
        if _is_id(current.get("id"))
    ]
    return rows


def _action_text(action: dict[str, Any]) -> str:
    """One Gen1 action in a line: its addresses (and that it is off)."""
    urls = clip(", ".join(action["urls"]), SHOW_LIMIT) or "–"
    return urls if action["enabled"] or not action["urls"] else f"{urls} (off)"


def _action_rows(backup: object, device: object) -> dict[str, list[Row]]:
    """Differences of the Gen1 actions, by name and index."""
    part: dict[str, list[Row]] = {"rows": [], "skipped": []}
    if backup is None:
        return part
    current = _gen1_actions(device)
    for (name, index), wanted in sorted(_gen1_actions(backup).items()):
        key = f"{name} ({index})"
        if (name, index) not in current:
            if wanted["urls"]:  # nothing to restore otherwise
                part["skipped"].append({"key": key, "reason": "unknown" if device is not None else "unreadable"})
        elif current[(name, index)] != wanted:
            part["rows"].append(
                {
                    "key": key, "state": "changed", "device": _action_text(current[(name, index)]),
                    "backup": _action_text(wanted), "name": name, "index": index, "item": wanted,
                }
            )  # fmt: skip
    return part


def compare(gen: int, backup: dict[str, Any], device: dict[str, Any]) -> dict[str, dict[str, list[Row]]]:
    """What restoring would change, per part of this generation:
    {part: {"rows": [...], "skipped": [{"key", "reason"}]}}.

    A row names one difference (ROW_FIELDS, see public_rows) and carries what writing
    it needs. state: "changed", "missing" (not on the device) or "extra" (only on the
    device: it is removed); the rows of the settings have none. skipped: settings of
    the backup that are not written – "unknown" (the firmware of the device does not
    have them), "fixed" (cannot be written), "unreadable" (Gen1 actions that cannot be
    read now)."""
    if gen >= 2:
        parts = _setting_rows(gen, backup.get("config") or {}, device.get("config") or {})
        parts[PART_SCRIPTS] = {
            "rows": _script_rows(backup.get("scripts") or [], device.get("scripts") or []),
            "skipped": [],
        }
        parts[PART_SCHEDULES] = {
            "rows": _list_rows(
                backup.get("schedules") or [],
                device.get("schedules") or [],
                lambda job: clip(job.get("timespec"), 60) or "–",
                _schedule_text,
            ),
            "skipped": [],
        }
        parts[PART_WEBHOOKS] = {
            "rows": _list_rows(
                backup.get("webhooks") or [],
                device.get("webhooks") or [],
                lambda hook: clip(hook.get("name"), 60) or f"Webhook {hook.get('id')}",
                _webhook_text,
            ),
            "skipped": [],
        }
        return parts
    parts = _setting_rows(
        gen, _gen1_settings(backup.get("settings") or {}), _gen1_settings(device.get("settings") or {})
    )
    parts[PART_ACTIONS] = _action_rows(backup.get("actions"), device.get("actions"))
    return parts


AFTER_ROWS = 100  # rows of each list of a comparison after an update kept at most


def after_update(gen: int, before: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """What an update changed, from the backup made right before it and the device read
    again afterwards: {"changed": [{"key", "before", "now"}], "new": [{"key", "value"}],
    "gone": [{"key", "before"}], "changed_count", "new_count", "gone_count",
    "scripts": {"before", "again", "stopped"}}.

    changed: settings with another value now ("now" "–": the whole component or Gen1
    channel that held the setting is no longer reported); new: settings the backup did
    not have – the new firmware brought them, with Shelly's default value; gone: settings
    the backup had that the device no longer reports although it still reports their
    holder (_holder) – only the firmware changes the shape of the config, so the new
    firmware removed them (e.g. ble.enable since Gen2+ firmware 2.0.0). Gone settings are
    no changes. Counters that change by themselves (GEN2_IGNORED, e.g. sys.cfg_rev) are
    never compared. scripts (Gen2+, Gen1 has none): how many scripts ran before the
    update, how many of them run again, and the names of the others."""
    if gen >= 2:
        old, new, walk_lists = before.get("config") or {}, now.get("config") or {}, False
    else:
        old, new = _gen1_settings(before.get("settings") or {}), _gen1_settings(now.get("settings") or {})
        walk_lists = True

    def compared(path: tuple[str, ...]) -> bool:
        """False for what is no setting (see _setting_rows) or belongs to the scripts."""
        return gen < 2 or not (len(path) < 2 or path in GEN2_IGNORED or path[0].startswith("script:"))

    changed: list[Row] = []
    gone: list[Row] = []
    for path, value in _leaves(old, walk_lists):
        if not compared(path):
            continue
        known, current = _dig(new, path)
        if not known and new and _dig(new, _holder(path, gen))[0]:
            # The device reports settings and still the holder, only not this field: the new firmware removed it
            gone.append({"key": _label(path, gen), "before": _show(value)})
        elif not known or current != value:
            changed.append({"key": _label(path, gen), "before": _show(value), "now": _show(current) if known else "–"})
    added: list[Row] = []
    for path, value in _leaves(new, walk_lists):
        if compared(path) and not _dig(old, path)[0]:
            added.append({"key": _label(path, gen), "value": _show(value)})
    ran = [str(s.get("name") or s.get("id")) for s in before.get("scripts") or [] if s.get("running") is True]
    running = {str(s.get("name") or s.get("id")) for s in now.get("scripts") or [] if s.get("running") is True}
    stopped = [name for name in ran if name not in running]
    return {
        "changed": sorted(changed, key=lambda r: r["key"])[:AFTER_ROWS],
        "new": sorted(added, key=lambda r: r["key"])[:AFTER_ROWS],
        "gone": sorted(gone, key=lambda r: r["key"])[:AFTER_ROWS],
        "changed_count": len(changed),
        "new_count": len(added),
        "gone_count": len(gone),
        "scripts": {"before": len(ran), "again": len(ran) - len(stopped), "stopped": stopped[:AFTER_ROWS]},
    }


def public_rows(rows: list[Row]) -> list[Row]:
    """Rows as the UI gets them: what a difference shows, without the write instructions."""
    return [{field: row[field] for field in ROW_FIELDS if field in row} for row in rows]


# --------------------------------------------------------------------------------------------- Writing


def _config_of(rows: list[Row]) -> dict[str, Any]:
    """The values of some rows of one component as the nested object SetConfig takes."""
    config: dict[str, Any] = {}
    for row in rows:
        node = config
        *parents, leaf = row["path"][1:]
        for key in parents:
            node = node.setdefault(key, {})
        node[leaf] = row["value"]
    return config


async def _set_config(target: Target, component: str, rows: list[Row]) -> bool:
    """Write some settings of one Gen2+ component. True if the device asks for a restart."""
    name, _, number = component.partition(":")
    params: dict[str, Any] = {"config": _config_of(rows)}
    if number.isdigit():
        params["id"] = int(number)
    answer = await target.rpc(f"{NAMESPACES.get(name, name.capitalize())}.SetConfig", params)
    return answer.get("restart_required") is True


async def _write_config(target: Target, rows: list[Row], errors: dict[str, str]) -> bool:
    """Write the differing settings component by component (parts "settings" and
    "network" of Gen2+). A component that refuses its values is written again value
    by value, so one refused value does not keep the others from being restored."""
    restart = False
    components: dict[str, list[Row]] = {}
    for row in rows:
        components.setdefault(row["path"][0], []).append(row)
    for component, group in components.items():
        try:
            restart |= await _set_config(target, component, group)
            continue
        except STOP_ERRORS:
            raise
        except ShellyError as err:
            if len(group) == 1:
                errors[group[0]["key"]] = error_text(err)
                continue
        for row in group:
            with _noted(errors, row["key"]):
                restart |= await _set_config(target, component, [row])
    return restart


def _chunks(code: str) -> Iterator[str]:
    """The code of a script in pieces of at most PUT_CHUNK bytes (never inside a character)."""
    start = size = 0
    for index, char in enumerate(code):
        width = 1 if char.isascii() else len(char.encode("utf-8", "surrogatepass"))
        if size + width > PUT_CHUNK:
            yield code[start:index]
            start, size = index, 0
        size += width
    if start < len(code):
        yield code[start:]


@contextlib.contextmanager
def _noted(errors: dict[str, str], key: str) -> Iterator[None]:
    """Write of one row: a refusal of the device (ShellyError) is noted under the row's
    key and the restore goes on; an authentication or certificate error (STOP_ERRORS) ends
    the restore, and any other exception (lost connection, timeout) propagates as well."""
    try:
        yield
    except STOP_ERRORS:
        raise
    except ShellyError as err:
        errors[key] = error_text(err)


async def _stop_script(target: Target, script_id: int) -> None:
    """Stop a script before it is written or removed (one that does not run answers with an error)."""
    try:
        await target.rpc("Script.Stop", {"id": script_id})
    except STOP_ERRORS:
        raise
    except ShellyError:
        pass


async def _write_scripts(target: Target, rows: list[Row], errors: dict[str, str]) -> bool:
    """Make the scripts equal to the backup: remove, create, write code and the start
    at boot. Written scripts stay stopped – _start_scripts starts what ran in the backup.
    The row of a completely written script is marked "written" (see _unwritten)."""
    for row in sorted(rows, key=lambda r: r["state"] != "extra"):  # removing first frees the places
        with _noted(errors, row["key"]):
            script_id = row["id"]
            if row["state"] == "extra":
                await _stop_script(target, script_id)
                await target.rpc("Script.Delete", {"id": script_id})
                continue
            item = row["item"]
            if script_id is None:
                script_id = (await target.rpc("Script.Create", {"name": item["name"]})).get("id")
                if not _is_id(script_id):
                    raise ShellyError("The device did not create the script")
            else:
                await _stop_script(target, script_id)
            if row["code"]:
                for number, chunk in enumerate(_chunks(str(item.get("code") or ""))):
                    await target.rpc("Script.PutCode", {"id": script_id, "code": chunk, "append": number > 0})
            config = {"name": item["name"], "enable": item.get("enable") is True}
            await target.rpc("Script.SetConfig", {"id": script_id, "config": config})
            row["written"] = True
    return False


def _unwritten(rows: list[Row]) -> set[str]:
    """Names of the scripts of the backup that _write_scripts did not write completely:
    interrupted in the middle of the code, refused or not reached."""
    return {str(row["key"]) for row in rows if row["state"] != "extra" and not row.get("written")}


async def _start_scripts(
    target: Target, backup: dict[str, Any], errors: dict[str, str], unwritten: Collection[str] = ()
) -> int:
    """Start the scripts that ran when the backup was made (after the restart, which
    stops every script that does not start at boot), except those named in unwritten (a
    stopped restore: their code is incomplete or not the one of the backup). Returns how
    many scripts that ran in the backup run now."""
    listed = {row.get("name"): row for row in await _listed(target, "Script.List", "scripts", MAX_SCRIPTS)}
    running = 0
    for script in backup.get("scripts") or []:
        current = listed.get(script.get("name"))
        if not script.get("running") or current is None:
            continue
        if current.get("running") is not True:
            if script.get("name") in unwritten:
                continue
            try:
                await target.rpc("Script.Start", {"id": current.get("id")})
            except STOP_ERRORS:
                raise
            except ShellyError as err:
                errors.setdefault(str(script.get("name")), f"Not started: {error_text(err)}")
                continue
        running += 1
    return running


async def _write_list(target: Target, rows: list[Row], errors: dict[str, str], namespace: str) -> bool:
    """Make the schedules or webhooks equal to the backup (namespace "Schedule" or
    "Webhook"): remove, change, create."""
    for row in sorted(rows, key=lambda r: r["state"] != "extra"):  # removing first frees the places
        with _noted(errors, row["key"]):
            if row["state"] == "extra":
                await target.rpc(f"{namespace}.Delete", {"id": row["id"]})
                continue
            body = {k: v for k, v in row["item"].items() if k != "id"}
            if row["state"] == "changed":
                await target.rpc(f"{namespace}.Update", {**body, "id": row["id"]})
            else:
                await target.rpc(f"{namespace}.Create", body)
    return False


def _gen1_place(path: tuple[str, ...]) -> tuple[str, str]:
    """(endpoint, parameter) that writes a Gen1 setting."""
    head = path[0]
    if head in GEN1_CHANNELS and len(path) >= 3 and path[1].isdigit():
        return f"/settings/{GEN1_CHANNELS[head]}/{path[1]}", "_".join(path[2:])
    if head in GEN1_NETWORK and len(path) == 2:
        return f"/settings/{head.removeprefix('wifi_')}", path[1]
    if path == ("cloud", "enabled"):
        return "/settings/cloud", "enabled"
    return "/settings", GEN1_PARAMS.get(path) or "_".join(path)


def _gen1_value(value: object) -> str | None:
    """A setting as the text of a Gen1 query parameter; None if it has no such form."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, list) and all(isinstance(v, (int, float, str)) and not isinstance(v, bool) for v in value):
        return ",".join(str(v) for v in value)
    return None


async def _write_gen1(target: Target, rows: list[Row], errors: dict[str, str]) -> bool:
    """Write the differing Gen1 settings endpoint by endpoint (parts "settings" and
    "network"). An endpoint that refuses its values is written again value by value."""
    places: dict[str, list[tuple[Row, tuple[str, str]]]] = {}
    for row in rows:
        endpoint, parameter = _gen1_place(row["path"])
        value = _gen1_value(row["value"])
        if value is None:
            errors[row["key"]] = "This value cannot be written to a Gen1 device"
        else:
            places.setdefault(endpoint, []).append((row, (parameter, value)))
    for endpoint, group in places.items():
        try:
            await target.get(endpoint, [pair for _row, pair in group])
            continue
        except STOP_ERRORS:
            raise
        except ShellyError as err:
            if len(group) == 1:
                errors[group[0][0]["key"]] = error_text(err)
                continue
        for row, pair in group:
            with _noted(errors, row["key"]):
                await target.get(endpoint, [pair])
    return False


async def _write_actions(target: Target, rows: list[Row], errors: dict[str, str]) -> bool:
    """Write the differing Gen1 actions (an action without addresses is emptied)."""
    for row in rows:
        item = row["item"]
        enabled = "true" if item["enabled"] else "false"
        params = [("index", str(row["index"])), ("name", row["name"]), ("enabled", enabled)]
        params += [("urls[]", url) for url in item["urls"]] or [("urls[]", "")]
        with _noted(errors, row["key"]):
            await target.get("/settings/actions", params)
    return False


async def _write(target: Target, part: str, rows: list[Row], errors: dict[str, str]) -> bool:
    """Write the differences of one part. True if the device asks for a restart."""
    if part in (PART_SETTINGS, PART_NETWORK):
        return await (_write_config if target.gen >= 2 else _write_gen1)(target, rows, errors)
    if part == PART_SCRIPTS:
        return await _write_scripts(target, rows, errors)
    if part == PART_ACTIONS:
        return await _write_actions(target, rows, errors)
    return await _write_list(target, rows, errors, "Schedule" if part == PART_SCHEDULES else "Webhook")


async def _restart(target: Target) -> bool:
    """Restart the device and wait until it answers again. False if it does not within RESTART_WAIT_S;
    a refused password or a certificate that needs a review (STOP_ERRORS) is raised at once."""
    try:
        await shelly.restart(target.session, target.gen, target.origin, target.auth)
    except STOP_ERRORS:
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
        return False
    await asyncio.sleep(RESTART_FIRST_S)
    deadline = time.monotonic() + RESTART_WAIT_S
    while time.monotonic() < deadline:
        try:
            await shelly.device_get(target.session, target.origin, "/shelly")
        except STOP_ERRORS:
            raise
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
            await asyncio.sleep(RESTART_POLL_S)
        else:
            return True
    return False


@contextlib.asynccontextmanager
async def _until(deadline: float, message: str) -> AsyncIterator[None]:
    """Stop the block at deadline (time of the event loop) with ShellyError(message); the
    TimeoutError of a single request inside it is raised unchanged."""
    limit = asyncio.timeout_at(deadline)
    try:
        async with limit:
            yield
    except TimeoutError:
        if not limit.expired():
            raise
        raise ShellyError(message) from None


async def restore(
    target: Target, backup: dict[str, Any], parts: Sequence[str], step: Callable[[str], None]
) -> dict[str, Any]:
    """Make the chosen parts of the device equal to the backup and read it again.

    Order: the parts as listed in GEN2_PARTS / GEN1_PARTS, a restart if the device
    asks for one, the scripts that ran in the backup are started, then everything is
    read again and compared. step is called with the part or step that begins. If the
    writing was stopped (lost), only scripts that were completely written or already equal
    are started; an interrupted one stays stopped and counts as open.

    Returns {"parts": [{"part", "total", "open", "skipped"}], "restart", "running",
    "confirmed", "lost"}: total = differences found before writing; open = what is
    not as in the backup afterwards, [{"key", "error"}] with the answer of the device
    where it refused something; restart None (not needed), True (answers again) or
    False; running = scripts running (None if the scripts were not restored);
    confirmed False if the device could not be read again – then nothing counts as
    applied; lost = the error after which the device stopped answering while it was
    written, or RESTORE_SLOW_WRITE / RESTORE_SLOW_VERIFY. Reading and writing share one
    limit (RESTORE_S), the restart and the reading afterwards have the same again. Raises if
    the device cannot be read at the start (also not in time) or rejects the password."""
    order = GEN2_PARTS if target.gen >= 2 else GEN1_PARTS
    chosen = [part for part in order if part in parts]
    clock = asyncio.get_running_loop().time
    deadline = clock() + RESTORE_S
    async with _until(deadline, RESTORE_SLOW_READ):
        current = await read(target)
    before = compare(target.gen, backup, current)
    errors: dict[str, dict[str, str]] = {part: {} for part in chosen}
    restart = False
    lost: str | None = None
    for part in chosen:
        step(part)
        try:
            async with _until(deadline, RESTORE_SLOW_WRITE):
                restart |= await _write(target, part, before[part]["rows"], errors[part])
        except STOP_ERRORS:
            raise
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            lost = error_text(err) or type(err).__name__
            break
    restarted: bool | None = None
    running: int | None = None
    after: dict[str, dict[str, list[Row]]] | None = None
    try:
        async with _until(clock() + RESTORE_S, RESTORE_SLOW_VERIFY):
            if restart and lost is None:
                step(STEP_RESTART)
                restarted = await _restart(target)
            step(STEP_VERIFY)
            if PART_SCRIPTS in chosen:
                unwritten = _unwritten(before[PART_SCRIPTS]["rows"]) if lost is not None else set()
                running = await _start_scripts(target, backup, errors[PART_SCRIPTS], unwritten)
            current = await read(target)
        after = compare(target.gen, backup, current)
    except STOP_ERRORS:
        raise
    except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
        lost = lost or error_text(err) or type(err).__name__
    results = []
    for part in chosen:
        rows = before[part]["rows"]
        refused = errors[part]
        if after is None:
            still = [{"key": row["key"], "error": refused.get(row["key"])} for row in rows]
        else:
            still = [{"key": row["key"], "error": refused.pop(row["key"], None)} for row in after[part]["rows"]]
            still += [{"key": key, "error": error} for key, error in refused.items()]  # e.g. a script not started
            if part == PART_SCRIPTS and lost is not None:  # also one that reads as equal, but was left stopped
                named = {entry["key"] for entry in still}
                still += [{"key": key, "error": None} for key in sorted(_unwritten(rows) - named)]
        results.append({"part": part, "total": len(rows), "open": still, "skipped": before[part]["skipped"]})
    return {"parts": results, "restart": restarted, "running": running, "confirmed": after is not None, "lost": lost}


# ------------------------------------------------------------------ Device backup (native)
# The device's own complete backup (component Sys, firmware 2.2.0 and later): the device
# writes a ZIP archive while it boots, encrypted with a key only it creates; the app
# downloads the archive in blocks and can upload it again to restore it. The key is
# returned once by Sys.CreateBackup and never kept by the device.

NATIVE_MIN_VERSION = (2, 2, 0)  # first firmware with a device backup and a default configuration

NATIVE_METHOD = "Sys.CreateBackup"  # listed by Shelly.ListMethods on a device that can do it

NATIVE_BLOCK = 8192  # bytes per Sys.DownloadBackup request

NATIVE_UPLOAD_BLOCK = 6144  # bytes per Sys.UploadBackup request at first (8 KiB as base64)

# Smallest block of an upload: a device that refuses a request as too large (HTTP 413)
# gets the whole backup again from offset 0 in blocks of half the size, down to this one
NATIVE_UPLOAD_MIN = 768

HTTP_TOO_LARGE = 413  # HTTP status of a request body larger than the device accepts

NATIVE_MAX = 2 * 1024 * 1024  # bytes; largest device backup accepted (a device reports about 40 KB)

# Most Sys.DownloadBackup requests for one device backup: a device delivers its backup of
# about 40 KB in a few full blocks; this still reads NATIVE_MAX in blocks of 1 KiB, and a
# device that sends ever shorter blocks is stopped
NATIVE_READS = 2048

NATIVE_KEY_MAX = 128  # characters; longest key accepted (the device creates about 30)

NATIVE_WAIT_S = 120  # longest wait for the device and its new backup after the restart

# Steps of a device backup and of its restore (progress of the dialogs)
NATIVE_CREATE = "create"
NATIVE_RESTART = "restart"
NATIVE_WAIT = "wait"
NATIVE_DOWNLOAD = "download"
NATIVE_UPLOAD = "upload"
NATIVE_RESTORE = "restore"

# The device did not answer again within NATIVE_WAIT_S (dialog, log)
NATIVE_GONE = "the device did not come back within 2 minutes"

# A device that no longer knows NATIVE_METHOD when its device backup starts (its firmware
# changed since it was asked for its methods)
NATIVE_UNSUPPORTED = "not supported by this device"


class MethodGoneError(ShellyError):
    """The device answered that it does not know the method of a device backup or a default
    configuration (NATIVE_UNSUPPORTED, DEFAULT_CONFIG_UNSUPPORTED); nothing was changed and it
    was not restarted. Raised for this answer only, never for another refusal or a missing
    answer: the callers note the function as not supported by the device."""


# Outcome of Sys.RestoreBackup (native_restore; result of the restore dialog and its log entry)
NATIVE_CONFIRMED = "confirmed"  # the device restarted after the command and answers again
NATIVE_UNCONFIRMED = "unconfirmed"  # the command was sent, but no restart of the device was detected
NATIVE_NOT_SENT = "not_sent"  # the command did not reach the device: nothing was restored

# Texts of the two outcomes that are not confirmed (log entry; the dialog has its own)
NATIVE_NO_RESTART = "No restart of the device was detected after the restore command"
NATIVE_UNSENT = "The restore command did not reach the device – nothing was restored"

# A device backup larger than NATIVE_MAX: read from the device, or in an imported file
NATIVE_TOO_LARGE = "The device backup is too large for this app"

# A device backup that is not encrypted holds the Wi-Fi password and other secrets in
# clear: it is never stored, offered or uploaded (dialog, log)
NATIVE_PLAIN = "The device backup is not encrypted – it was discarded"

# A device backup delivered in more than NATIVE_READS blocks (nothing stored)
NATIVE_TOO_MANY_PARTS = "The device delivered its backup in too many parts – nothing was stored"


# The manifest of a device backup: the one entry the device leaves unencrypted (its fields,
# among them "encrypt", are what Sys.UploadBackup reports); found by the base name of the
# entry without its extension, in any case (e.g. manifest.json)
NATIVE_MANIFEST = "manifest"

NATIVE_MANIFEST_MAX = 64 * 1024  # bytes; largest manifest read (a device writes a few hundred)

NATIVE_LOG_ENTRIES = 40  # entries named at most when an archive is refused as not encrypted

# Errors of zipfile while an archive or the manifest in it is read
_ZIP_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError, EOFError, RuntimeError,
               NotImplementedError, zlib.error)  # fmt: skip


def _encrypted_entry(entry: zipfile.ZipInfo) -> bool:
    """True if the ZIP entry carries the flag of an encrypted entry (bit 0 of its general
    purpose flags; AES entries of the WinZip format, compression method 99, set it too)."""
    return bool(entry.flag_bits & 0x1)


def _is_manifest(entry: zipfile.ZipInfo) -> bool:
    """True if the entry is named like the manifest of a device backup (NATIVE_MANIFEST)."""
    return not entry.is_dir() and PurePosixPath(entry.filename).stem.casefold() == NATIVE_MANIFEST


def _manifest_of(packed: zipfile.ZipFile, entry: zipfile.ZipInfo) -> dict[str, Any] | None:
    """The manifest entry as a JSON object if it is unencrypted and readable, else None.
    At most NATIVE_MANIFEST_MAX bytes are read."""
    if _encrypted_entry(entry) or entry.file_size > NATIVE_MANIFEST_MAX:
        return None
    try:
        with packed.open(entry) as stream:
            raw = stream.read(NATIVE_MANIFEST_MAX + 1)
        manifest = shelly.parse_json(raw) if len(raw) <= NATIVE_MANIFEST_MAX else None
    except (*_ZIP_ERRORS, UnicodeDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _manifest_encrypt(packed: zipfile.ZipFile, entry: zipfile.ZipInfo) -> bool:
    """True if the manifest entry is unencrypted, readable as a JSON object and says
    "encrypt": true (see _manifest_of)."""
    manifest = _manifest_of(packed, entry)
    return manifest is not None and manifest.get("encrypt") is True


def native_manifest(archive: bytes) -> dict[str, Any]:
    """The manifest of a device backup as the archive holds it (the one unencrypted entry,
    see _manifest_of): its fields "model" and "app_name" name the model the backup was made
    on. Empty if the archive has no single readable manifest."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as packed:
            manifests = [entry for entry in packed.infolist() if _is_manifest(entry)]
            found = _manifest_of(packed, manifests[0]) if len(manifests) == 1 else None
    except _ZIP_ERRORS:
        return {}
    return found or {}


def native_encrypted(archive: bytes) -> bool:
    """True if the archive is a device backup that is encrypted: a ZIP file with exactly one
    manifest (unencrypted, see _manifest_encrypt) that says "encrypt": true, and at least one
    other entry, every one of which carries the flag of an encrypted entry (directory entries
    without data hold nothing and are not counted). Only the directory and the manifest are
    read, nothing is decrypted. An archive that is no ZIP file, has no readable manifest or
    nothing besides it counts as not encrypted."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as packed:
            entries = packed.infolist()
            manifests = [entry for entry in entries if _is_manifest(entry)]
            if len(manifests) != 1 or not _manifest_encrypt(packed, manifests[0]):
                return False
    except _ZIP_ERRORS:
        return False
    others = [e for e in entries if e is not manifests[0] and not (e.is_dir() and e.file_size == 0)]
    return bool(others) and all(_encrypted_entry(entry) for entry in others)


def native_entries(archive: bytes) -> str:
    """The names of the entries of an archive with their encryption flag, for the log when
    it is refused as not encrypted: "name (encrypted), name (plain), …" (names only, without
    control characters, at most NATIVE_LOG_ENTRIES; never any content)."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as packed:
            entries = packed.infolist()
    except _ZIP_ERRORS:
        return "no ZIP archive"
    if not entries:
        return "no entries"
    named = [
        f"{shelly.plain(entry.filename, 120)} ({'encrypted' if _encrypted_entry(entry) else 'plain'})"
        for entry in entries[:NATIVE_LOG_ENTRIES]
    ]
    more = len(entries) - len(named)
    return ", ".join(named) + (f", … {more} more" if more > 0 else "")


def native_refused(archive: bytes, where: str) -> bool:
    """True if the archive must be refused because it is not encrypted (native_encrypted);
    then a warning names where it was refused and its entries with their encryption flag
    (native_entries), so that an archive of another layout can be recognised. `where` may
    carry a device name from an imported file, so it is cleaned like plain."""
    if native_encrypted(archive):
        return False
    entries = native_entries(archive)
    log.warning("%s: device backup refused as not encrypted; entries: %s", shelly.plain(where, 120), entries)
    return True


def native_capable(gen: object, version: object, battery: object) -> bool:
    """True if a device can have a device backup by what is known of it: Gen2+, no battery
    device (it sleeps and cannot be restarted on demand), firmware 2.2.0 or later. Whether
    it really has one says native_supported (the list of its methods)."""
    if not isinstance(gen, int) or gen < 2 or battery is True:
        return False
    try:
        return shelly.parse_version(version)[:3] >= NATIVE_MIN_VERSION
    except ShellyError:
        return False


async def listed_methods(target: Target) -> frozenset[str]:
    """The RPC methods the device lists (Shelly.ListMethods); empty for a device without
    that list. A sign-in block is raised (no further request)."""
    try:
        answer = await target.rpc("Shelly.ListMethods")
    except UnsupportedError:
        return frozenset()
    methods = answer.get("methods")
    return frozenset(m for m in methods if isinstance(m, str)) if isinstance(methods, list) else frozenset()


async def native_supported(target: Target) -> bool:
    """True if the device lists Sys.CreateBackup (Shelly.ListMethods); a device without that
    list has no device backup. A sign-in block is raised (no further request)."""
    return NATIVE_METHOD in await listed_methods(target)


def native_key(value: object) -> str:
    """A key as the device creates and the user enters it: printable, 1 to NATIVE_KEY_MAX
    characters, spaces around it removed; ValueError otherwise (the text names no value)."""
    text = value.strip() if isinstance(value, str) else ""
    if not 0 < len(text) <= NATIVE_KEY_MAX or not text.isprintable():
        raise ValueError("Enter the key of the device backup")
    return text


def _starting(err: AuthError, restarted: bool, refused: bool) -> bool:
    """Whether a refused sign-in while waiting for a restart (after Sys.CreateBackup or
    Sys.CreateDefaultConfig) only means that the device is not ready yet: the nonce of the
    challenge came from the process before the restart, or the clock of the starting device
    jumped. True – ask again in the next round – unless the sign-in block of the device
    (AuthBlockedError, HTTP 429) answered, the restart was already seen (its uptime was read
    with these credentials) or an earlier round since the last accepted sign-in was refused as
    well (refused; rounds without an answer in between do not count): then it is a
    refused password, and the wait ends with it. So at most two more refused attempts reach
    the device; certificate errors never come here (they end the wait at once)."""
    return not isinstance(err, AuthBlockedError) and not restarted and not refused


async def _backup_status(target: Target) -> tuple[object, object, float | None]:
    """(created, error, uptime) of the device backup as Sys.GetStatus reports it."""
    status = await target.rpc("Sys.GetStatus")
    found = status.get("backup")
    backup: dict[str, Any] = found if isinstance(found, dict) else {}
    uptime = status.get("uptime")
    seconds = float(uptime) if isinstance(uptime, (int, float)) and not isinstance(uptime, bool) else None
    return backup.get("created"), backup.get("error"), seconds


async def native_create(target: Target, step: Callable[[str], None]) -> tuple[bytes, str]:
    """Make a device backup and download it: Sys.CreateBackup with encryption (always: the
    device creates the key), Shelly.Reboot (the device writes the backup while it starts),
    wait until Sys.GetStatus reports a new backup, then download it in blocks. step is
    called with each step that begins. Returns (archive, key); ShellyError if the device
    refuses, does not know the method (MethodGoneError, no restart), returns no key,
    reports an error of the backup, does not come back within
    NATIVE_WAIT_S or delivers an archive that is not encrypted (native_encrypted). Every
    request goes through the transport of the shelly module (HTTPS with the device's pin
    where it has one); a refused password or a certificate that needs a review
    (STOP_ERRORS) is raised at once – while waiting for the restart a refused sign-in counts
    as "not ready yet" as long as _starting says so."""
    before, _error, _uptime = await _backup_status(target)
    step(NATIVE_CREATE)
    try:
        answer = await target.rpc(NATIVE_METHOD, {"encrypt": True})
    except UnsupportedError:
        raise MethodGoneError(NATIVE_UNSUPPORTED) from None
    try:
        key = native_key(answer.get("key"))
    except ValueError:
        raise ShellyError("The device returned no key for the backup – nothing was stored") from None
    step(NATIVE_RESTART)
    try:
        await shelly.restart(target.session, target.gen, target.origin, target.auth)
    except STOP_ERRORS:
        raise
    except (TimeoutError, aiohttp.ClientError, OSError):
        pass  # the device may restart before its answer arrives
    started = time.monotonic()
    step(NATIVE_WAIT)
    await asyncio.sleep(RESTART_FIRST_S)
    answered = refused = False  # refused: an earlier round was a refused sign-in (see _starting)
    while time.monotonic() - started < NATIVE_WAIT_S:
        try:
            created, error, uptime = await _backup_status(target)
        except AuthError as err:
            if not _starting(err, answered, refused):
                raise  # a refused password: no silence, no further wait
            refused = True
            await asyncio.sleep(RESTART_POLL_S)
            continue
        except STOP_ERRORS:
            raise  # a certificate to review: no silence, no further wait
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
            await asyncio.sleep(RESTART_POLL_S)
            continue
        refused = False
        # Restarted: running for less time than has passed since the restart was asked for
        restarted = uptime is not None and uptime < time.monotonic() - started + RESTART_POLL_S
        answered = answered or restarted
        if created is not None and created != before and not error:
            break
        if restarted and error:
            raise ShellyError(f"The device could not create the backup ({plain(error, 120)})")
        await asyncio.sleep(RESTART_POLL_S)
    else:
        if answered:
            raise ShellyError("The device restarted but reported no new backup – nothing was stored")
        raise ShellyError(f"Not stored – {NATIVE_GONE}")
    step(NATIVE_DOWNLOAD)
    archive = await native_download(target)
    if native_refused(archive, f"{clip(target.origin, 80)}: new device backup"):
        raise ShellyError(NATIVE_PLAIN)
    return archive, key


async def native_download(target: Target) -> bytes:
    """The device backup the device holds, read in blocks of NATIVE_BLOCK (Sys.DownloadBackup:
    base64 data and the bytes left; a shorter block is accepted). ShellyError for a broken
    answer, a backup larger than NATIVE_MAX or one that needs more than NATIVE_READS requests."""
    blob = bytearray()
    for _ in range(NATIVE_READS):
        answer = await target.rpc("Sys.DownloadBackup", {"offset": len(blob), "len": NATIVE_BLOCK})
        data, left = answer.get("data"), answer.get("left")
        try:
            part = base64.b64decode(data if isinstance(data, str) else "", validate=True)
        except ValueError:
            raise ShellyError("Invalid backup data from the device") from None
        if isinstance(left, bool) or not isinstance(left, int) or left < 0 or (left and not part):
            raise ShellyError("Invalid backup data from the device")
        blob += part
        if len(blob) + left > NATIVE_MAX:
            raise ShellyError(NATIVE_TOO_LARGE)
        if not left:
            break
    else:
        raise ShellyError(NATIVE_TOO_MANY_PARTS)
    if not blob:
        raise ShellyError("The device holds no backup")
    return bytes(blob)


async def native_upload(target: Target, blob: bytes) -> tuple[dict[str, Any], int]:
    """Upload a device backup in blocks (Sys.UploadBackup; offset 0 starts anew) and return
    the manifest the device reads from it: {"model", "app_name", "fw_ver", "device_name",
    "encrypt", "created_at"} (texts clipped; missing fields None), with the block size used.
    Blocks start at NATIVE_UPLOAD_BLOCK bytes; a device that refuses a request as too large
    (HTTP 413) gets the whole backup again from offset 0 in blocks of half the size, down to
    NATIVE_UPLOAD_MIN; a refusal at that size is raised like any other."""
    block = NATIVE_UPLOAD_BLOCK
    while True:
        try:
            answer = await _upload_blocks(target, blob, block)
            break
        except RejectedError as err:
            if err.status != HTTP_TOO_LARGE or block // 2 < NATIVE_UPLOAD_MIN:
                raise
            log.info(
                "%s: device backup upload in blocks of %d bytes refused as too large, again in blocks of %d bytes",
                clip(target.origin, 80), block, block // 2,
            )  # fmt: skip
            block //= 2
    found = answer.get("manifest")
    manifest: dict[str, Any] = found if isinstance(found, dict) else {}
    # Device texts: cleaned like plain, they reach log lines and the activity log
    view: dict[str, Any] = {key: plain(manifest.get(key), 64) or None for key in ("model", "app_name", "fw_ver")}
    view["device_name"] = plain(manifest.get("device_name"), 64) or None
    view["encrypt"] = manifest.get("encrypt") if isinstance(manifest.get("encrypt"), bool) else None
    created = manifest.get("created_at")
    view["created_at"] = created if isinstance(created, int) and not isinstance(created, bool) else None
    if view["encrypt"] is False:
        raise ShellyError("The device reads the backup as not encrypted – nothing was restored")
    return view, block


async def _upload_blocks(target: Target, blob: bytes, block: int) -> dict[str, Any]:
    """Send the whole backup from offset 0 in blocks of block bytes (the last one with
    final true) and return the device's answer to the last request."""
    answer: dict[str, Any] = {}
    for offset in range(0, len(blob), block):
        part = blob[offset : offset + block]
        final = offset + len(part) >= len(blob)
        answer = await target.rpc(
            "Sys.UploadBackup", {"offset": offset, "data": base64.b64encode(part).decode(), "final": final}
        )
    return answer


async def native_restore(target: Target, key: str | None, step: Callable[[str], None]) -> tuple[str, bool]:
    """Restore the uploaded device backup (Sys.RestoreBackup: the device erases its file
    system, writes the backup and restarts at once) and wait until it answers again (step
    NATIVE_WAIT). Returns (outcome, back): NATIVE_CONFIRMED once a restart is seen – the
    device answers with an uptime shorter than the time since the command was sent; while the
    uptime can be asked, nothing else counts; a request for it that is lost (no answer in time,
    a closed connection, an error answer) is asked again in the next round. Only once it cannot
    be asked (the device refuses the credentials for it, e.g. the restored setup has another
    password, or it reports no uptime) does a sign of a restart stand in for it: the command went
    without an answer in time, the connection closed without an answer, or the device stopped
    answering for a while and answers again. NATIVE_UNCONFIRMED if no restart is detected within NATIVE_WAIT_S
    (back: whether the device answered at all); NATIVE_NOT_SENT if no connection to the
    device could be made for the command, also none within its connection limit (nothing was
    restored, no wait).
    A refusal of the device (e.g. a wrong key) is raised as ShellyError, and so is a
    password refused for the command or a certificate to review while waiting. The uptime
    is asked with the credentials of the device until it refuses them (the restored setup
    may carry another password); /shelly needs none."""
    sent = time.monotonic()  # the device cannot restart before the command is sent
    gone = answered = silent = False
    try:
        await target.rpc("Sys.RestoreBackup", {"key": key} if key else {})
    except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
        return NATIVE_NOT_SENT, True  # no connection: the request never reached the device
    except aiohttp.ServerDisconnectedError:
        gone = True  # the connection closed before an answer: a restart, or only a stale keep-alive connection
    except TimeoutError:
        silent = True  # sent, no answer in time: a slow device answers with its uptime
    except (aiohttp.ClientError, OSError):
        pass  # sent: the device may restart before its answer
    step(NATIVE_WAIT)
    await asyncio.sleep(RESTART_FIRST_S)
    deadline = time.monotonic() + NATIVE_WAIT_S
    ask_uptime = True
    while time.monotonic() < deadline:
        try:
            await shelly.device_get(target.session, target.origin, "/shelly")
        except STOP_ERRORS:
            raise  # e.g. another certificate after the restore: the device answers, but is not trusted
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
            gone = True  # a restart, or only one request lost (e.g. weak Wi-Fi): the uptime tells
            await asyncio.sleep(RESTART_POLL_S)
            continue
        answered = True
        if ask_uptime:
            try:
                _created, _error, uptime = await _backup_status(target)
            except (CertificateUntrustedError, CertificateChangedError):
                raise
            except AuthError:
                ask_uptime = False  # the restored setup has another password: the uptime cannot be asked
            except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
                pass  # only this request lost (e.g. weak Wi-Fi): the uptime is asked again in the next round
            else:
                ask_uptime = uptime is not None  # a device that reports no uptime cannot tell
                if uptime is not None and uptime < time.monotonic() - sent + RESTART_POLL_S:
                    return NATIVE_CONFIRMED, True
        if (gone or silent) and not ask_uptime:
            return NATIVE_CONFIRMED, True  # no uptime to tell: the sign of a restart counts
        await asyncio.sleep(RESTART_POLL_S)
    return NATIVE_UNCONFIRMED, answered


# ------------------------------------------------------------------ Default configuration
# The device keeps a copy of its whole current setup (component Sys, firmware 2.2.0 and
# later, detected like the device backup): a factory reset then restores that setup instead
# of emptying the device. The first Sys.CreateDefaultConfig sets its password; replacing and
# removing it need the same password (lost: only the button on the device itself, held for
# 30 seconds, returns it to its true factory settings). The device stores it while it
# restarts; Sys.ClearDefaultConfig removes it without a restart. The password is sent to the
# device only (through the transport of the shelly module) and never kept here.

DEFAULT_CONFIG_METHOD = "Sys.CreateDefaultConfig"  # listed by Shelly.ListMethods on a device that can do it

# A device that cannot keep a default configuration (also one whose firmware no longer knows
# the methods when it is set, replaced or removed)
DEFAULT_CONFIG_UNSUPPORTED = "This Shelly cannot keep a default configuration"

DEFAULT_CONFIG_TOO_BIG = -108  # error code: the setup does not fit ("Not enough space (N > M bytes)"); nothing changed

# Steps of setting a default configuration (progress of the dialog)
DEFAULT_REQUEST = "request"
DEFAULT_RESTART = "restart"

# The numbers of the device's "Not enough space (61234 > 57344 bytes)"
_SPACE_RE = re.compile(r"\(\s*(\d+)\s*>\s*(\d+)\s*bytes\s*\)")


class DefaultConfigTooBig(ShellyError):
    """The device refused the default configuration: the setup needs more space than it may
    take (error DEFAULT_CONFIG_TOO_BIG). Nothing was changed and the device was not
    restarted. needed / limit: the bytes the device named (None if its message had none)."""

    def __init__(self, detail: str) -> None:
        """Error with the device's message; its numbers are read from it."""
        found = _SPACE_RE.search(detail)
        self.needed = int(found.group(1)) if found else None
        self.limit = int(found.group(2)) if found else None
        super().__init__(f"Not enough space on the device – nothing was changed ({clip(detail, 120)})")


def _number(value: object) -> int | None:
    """A whole number reported by the device (a float is cut), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def default_config_view(found: object) -> dict[str, Any] | None:
    """The default configuration as Sys.GetStatus reports it ("default_config"), cleaned:
    {"exists", "created" (seconds or None), "error" (device text or None), "max_size"
    (bytes or None)}; None if the device reports no such object."""
    if not isinstance(found, dict):
        return None
    error = shelly.plain(found.get("error"), 160) if found.get("error") else ""
    return {
        "exists": found.get("exists") is True,
        "created": _number(found.get("created")),
        "error": error or None,
        "max_size": _number(found.get("max_size")),
    }


async def _default_status(target: Target) -> tuple[dict[str, Any] | None, float | None]:
    """(default configuration as default_config_view returns it, uptime) from Sys.GetStatus."""
    status = await target.rpc("Sys.GetStatus")
    uptime = status.get("uptime")
    seconds = float(uptime) if isinstance(uptime, (int, float)) and not isinstance(uptime, bool) else None
    return default_config_view(status.get("default_config")), seconds


async def default_config_status(target: Target) -> dict[str, Any] | None:
    """The default configuration of the device now (see default_config_view)."""
    view, _uptime = await _default_status(target)
    return view


async def default_config_create(
    target: Target, password: str, step: Callable[[str], None]
) -> tuple[dict[str, Any], int]:
    """Set the current setup as the default configuration of the device (or replace it):
    Sys.CreateDefaultConfig with the password, Shelly.Reboot (the device stores it while it
    starts), then wait until Sys.GetStatus reports it. step is called with each step that
    begins. Returns (default configuration as default_config_view reports it, seconds from
    the restart until the device confirmed it).

    Raised: DefaultConfigTooBig when the setup does not fit (nothing changed, no restart);
    MethodGoneError if the device does not know the method (the same);
    the device's refusal (e.g. a wrong password) as DeviceError (nothing changed, no
    restart); ShellyError if the device reports an error of the default configuration after
    the restart or does not confirm it within NATIVE_WAIT_S. A refused password or a
    certificate that needs a review (STOP_ERRORS) is raised at once – while waiting for the
    restart a refused sign-in counts as "not ready yet" as long as _starting says so."""
    before = await default_config_status(target)
    created_before = before["created"] if before and before["exists"] else None
    step(DEFAULT_REQUEST)
    try:
        await target.rpc(DEFAULT_CONFIG_METHOD, {"password": password})
    except UnsupportedError:
        raise MethodGoneError(DEFAULT_CONFIG_UNSUPPORTED) from None
    except DeviceError as err:
        if err.code == DEFAULT_CONFIG_TOO_BIG:
            raise DefaultConfigTooBig(err.detail) from None
        raise
    step(DEFAULT_RESTART)
    try:
        await shelly.restart(target.session, target.gen, target.origin, target.auth)
    except STOP_ERRORS:
        raise
    except (TimeoutError, aiohttp.ClientError, OSError):
        pass  # the device may restart before its answer arrives
    started = time.monotonic()
    await asyncio.sleep(RESTART_FIRST_S)
    answered = refused = False  # refused: an earlier round was a refused sign-in (see _starting)
    while time.monotonic() - started < NATIVE_WAIT_S:
        try:
            view, uptime = await _default_status(target)
        except AuthError as err:
            if not _starting(err, answered, refused):
                raise  # a refused password: no silence, no further wait
            refused = True
            await asyncio.sleep(RESTART_POLL_S)
            continue
        except STOP_ERRORS:
            raise  # a certificate to review: no silence, no further wait
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
            await asyncio.sleep(RESTART_POLL_S)
            continue
        refused = False
        # Restarted: running for less time than has passed since the restart was asked for
        restarted = uptime is not None and uptime < time.monotonic() - started + RESTART_POLL_S
        answered = answered or restarted
        if view and view["exists"]:
            fresh = view["created"] is not None and view["created"] != created_before
            if fresh or (restarted and view["created"] is None):
                return view, max(1, round(time.monotonic() - started))
        if restarted and view and view["error"]:
            raise ShellyError(f"The device could not store the default configuration ({view['error']})")
        await asyncio.sleep(RESTART_POLL_S)
    if answered:
        raise ShellyError("The device restarted but reported no new default configuration")
    raise ShellyError(f"Not confirmed – {NATIVE_GONE}")


async def default_config_clear(target: Target, password: str) -> None:
    """Remove the default configuration of the device (Sys.ClearDefaultConfig with its
    password; no restart). The device's refusal (e.g. a wrong password) is raised as
    DeviceError, a device that does not know the method as MethodGoneError
    – nothing was changed."""
    try:
        await target.rpc("Sys.ClearDefaultConfig", {"password": password})
    except UnsupportedError:
        raise MethodGoneError(DEFAULT_CONFIG_UNSUPPORTED) from None
