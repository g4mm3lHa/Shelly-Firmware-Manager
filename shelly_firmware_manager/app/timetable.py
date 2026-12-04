"""Schedules of the Schedules tab and the installation time of "Install at": validation
and the next run (pure functions; the manager runs them, see manager_schedules).

A schedule does one action on a set of Shellys at a local clock time of Home Assistant
(time zone as in schedule.py). Stored in state.json as a list of objects:

    {"id", "name", "on", "action", "pause", "backup_type", "time", "repeat", "devices",
     "anchor", "next", "last"[, "paused"]}

- action: one of ACTIONS (one action per schedule); pause: seconds between two device
  restarts (restart only, 0 = all at once).
- repeat: {"kind": "daily"} | {"kind": "weekdays", "days": [0..6]} (Monday = 0) |
  {"kind": "every", "n": days}; "every" counts from its anchor, the date of the first run
  after the schedule was saved with this repeat and time.
- devices: "all" (every listed Shelly, new ones included), a list of HA device IDs or
  {"areas": [area names]} (the Shellys in these Home Assistant areas at the time of a
  run, new ones included; "" = the Shellys without an area).
- next: epoch of the next run (None while the schedule is off); last: result of the
  last run {"at", "severity", "text"} with "counts" {done, total, unchanged, unreachable,
  refused, left} of a run, or severity "missed" with the "reason" for a run the app missed.
- action "backup" stores the settings of each device as a backup – only of devices whose
  settings changed since their newest backup (counts "unchanged" otherwise). backup_type
  (backup only, else None): "app" (missing in older entries) or "native" – a device backup
  of every device at every run (it restarts; no "unchanged"), see manager_backups.
- paused (only while set): set by the app when it switched a schedule off by itself
  ("keys": device backups while their keys are not stored); dropped when it is saved again.

DST as for the check schedule: a clock time inside a spring-forward gap runs at the first
valid instant after the gap, a repeated autumn time at its first occurrence.
"""

import re
import secrets
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from schedule import instant
from shelly import plain, usable_time

# Actions of a schedule -> label in the log and in notifications
ACTIONS = {
    "restart": "Restart",
    "cloud_on": "Cloud on",
    "cloud_off": "Cloud off",
    "ble_on": "Bluetooth on",
    "ble_off": "Bluetooth off",
    "backup": "Backup",
}
# Backup type of the action "backup" -> label in the log ("app" first: the default)
BACKUP_TYPES = {"app": "App backup", "native": "Device backup (native)"}
# Device setting written by the cloud and Bluetooth actions: action -> (setting, value)
SETTING_ACTIONS = {
    "cloud_on": ("cloud", True),
    "cloud_off": ("cloud", False),
    "ble_on": ("ble", True),
    "ble_off": ("ble", False),
}
REPEATS = ("daily", "weekdays", "every")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PAUSE_DEFAULT_S = 3  # default pause between two restarts
PAUSE_MAX_S = 600  # longest pause between two restarts
EVERY_MAX_DAYS = 365  # "Every n days": 1–365
NAME_MAX = 64  # characters of a schedule name
MAX_SCHEDULES = 50  # schedules kept at most
MAX_DEVICES = 500  # devices of one schedule
MAX_AREAS = 100  # areas of one schedule
AREA_MAX = 64  # characters of an area name
INSTALL_AHEAD_S = 7 * 86400  # "Install at": at most 7 days ahead
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_RE = re.compile(r"^[0-9a-f]{12}$")  # ID of a schedule (also checked for IDs from the URL)
DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def local_text(ts: float, tz: tzinfo) -> str:
    """"YYYY-MM-DD HH:MM" of an epoch in the time zone of Home Assistant (UI and log)."""
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


def install_time(text: object, now: float, tz: tzinfo) -> float:
    """Epoch of an "Install at" time "YYYY-MM-DDTHH:MM" (local time of Home Assistant):
    in the future and at most INSTALL_AHEAD_S ahead; ValueError otherwise."""
    if not isinstance(text, str) or "T" not in text:
        raise ValueError("Install at: date and time expected")
    day_text, clock = text.split("T", 1)
    if not DATE_RE.fullmatch(day_text) or not TIME_RE.fullmatch(clock):
        raise ValueError("Install at: date and time expected")
    try:
        day = date.fromisoformat(day_text)
    except ValueError:
        raise ValueError("Install at: date and time expected") from None
    at = instant(day, clock, tz)
    if at <= now:
        raise ValueError("Install at: choose a time in the future")
    if at - now > INSTALL_AHEAD_S:
        raise ValueError("Install at: at most 7 days ahead")
    return at


def validate(data: object, known_devices: set[str] | None) -> dict[str, Any]:
    """The user-editable fields of a schedule, checked; ValueError with a readable
    message otherwise. Device IDs must be listed devices (known_devices; None: only
    their form is checked)."""
    if not isinstance(data, dict):
        raise ValueError("JSON object expected")
    raw = data.get("name")
    name = plain(raw, NAME_MAX + 1).strip() if isinstance(raw, str) else ""
    if not name:
        raise ValueError("Enter a name for the schedule")
    if len(name) > NAME_MAX:
        raise ValueError(f"Name: at most {NAME_MAX} characters")
    action = data.get("action")
    if action not in ACTIONS:
        raise ValueError("Action: unknown")
    clock = data.get("time")
    if not isinstance(clock, str) or not TIME_RE.fullmatch(clock):
        raise ValueError("Time: HH:MM (00:00–23:59) expected")
    on = data.get("on", True)
    if not isinstance(on, bool):
        raise ValueError("on: true or false expected")
    pause = data.get("pause", PAUSE_DEFAULT_S)
    if isinstance(pause, bool) or not isinstance(pause, int) or not 0 <= pause <= PAUSE_MAX_S:
        raise ValueError(f"Pause between devices: whole number of seconds between 0 and {PAUSE_MAX_S}")
    backup_type = data.get("backup_type") or "app"
    if action == "backup" and (not isinstance(backup_type, str) or backup_type not in BACKUP_TYPES):
        raise ValueError("Backup type: unknown")
    return {
        "name": name,
        "on": on,
        "action": action,
        "pause": pause if action == "restart" else None,
        "backup_type": backup_type if action == "backup" else None,
        "time": clock,
        "repeat": _repeat(data.get("repeat")),
        "devices": _devices(data.get("devices"), known_devices),
    }


def _repeat(value: object) -> dict[str, Any]:
    """Checked repeat rule (see the module docstring)."""
    kind = value.get("kind") if isinstance(value, dict) else None
    if kind not in REPEATS or not isinstance(value, dict):
        raise ValueError("Repeat: daily, on weekdays or every n days expected")
    if kind == "weekdays":
        days = value.get("days")
        valid = isinstance(days, list) and all(isinstance(d, int) and not isinstance(d, bool) for d in days)
        if not valid or not days or not all(0 <= d <= 6 for d in days):
            raise ValueError("Repeat: choose at least one weekday")
        return {"kind": kind, "days": sorted(set(days))}
    if kind == "every":
        n = value.get("n")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= EVERY_MAX_DAYS:
            raise ValueError(f"Repeat: every 1–{EVERY_MAX_DAYS} days")
        return {"kind": kind, "n": n}
    return {"kind": kind}


def _devices(value: object, known: set[str] | None) -> str | list[str] | dict[str, list[str]]:
    """"all", a non-empty list of listed device IDs (unknown IDs are refused; known
    None: any ID of the right form) or {"areas": [names]} (at least one area; an area
    is not checked against Home Assistant: it may be renamed or empty for a while)."""
    if value == "all":
        return "all"
    if isinstance(value, dict):
        return {"areas": _areas(value.get("areas"))}
    if not isinstance(value, list) or not value or len(value) > MAX_DEVICES:
        raise ValueError("Devices: “All Shellys” or at least one device expected")
    ids = []
    for item in value:
        if not isinstance(item, str) or not DEVICE_ID_RE.fullmatch(item) or (known is not None and item not in known):
            raise ValueError("Devices: unknown device")
        if item not in ids:
            ids.append(item)
    return ids


def _areas(value: object) -> list[str]:
    """Area names of a schedule: at least one, each at most AREA_MAX characters, no
    duplicates ("" = the Shellys without an area)."""
    if not isinstance(value, list) or not value or len(value) > MAX_AREAS:
        raise ValueError("Devices: choose at least one area")
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) > AREA_MAX or plain(item, AREA_MAX + 1) != item:
            raise ValueError("Devices: unknown area")
        if item not in names:
            names.append(item)
    return names


def chosen_devices(devices: object, areas: dict[str, str | None]) -> list[str]:
    """Device IDs a schedule names now: every listed device ("all"), the listed IDs, or
    the devices whose area (areas: device ID -> area name or None) is one of its areas."""
    if devices == "all":
        return list(areas)
    if isinstance(devices, dict):
        wanted = set(devices.get("areas") or [])
        return [device_id for device_id, area in areas.items() if (area or "") in wanted]
    return list(devices) if isinstance(devices, list) else []


def _epoch(value: object) -> bool:
    """True for a number usable as epoch (not a bool; finite and in range, see usable_time)."""
    return usable_time(value)


def check_stored(item: object) -> dict[str, Any]:
    """A schedule read from state.json, checked like a saved one (validate; device IDs
    only by their form, an empty device list only on a switched-off schedule – see
    manager_schedules._strike_devices) plus its timetable fields: id, anchor (ISO
    date or None), next (epoch or None) and last (object or None). ValueError for a
    damaged entry."""
    if not isinstance(item, dict) or not ID_RE.fullmatch(str(item.get("id") or "")):
        raise ValueError("no valid ID")
    emptied = item.get("devices") == [] and item.get("on") is False
    # pause is stored as None for actions other than restart
    pause = item.get("pause") if item.get("action") == "restart" else 0
    clean = validate({**item, "pause": pause, **({"devices": "all"} if emptied else {})}, None)
    if emptied:
        clean["devices"] = []
    anchor, upcoming, last = item.get("anchor"), item.get("next"), item.get("last")
    if anchor is not None:
        if not isinstance(anchor, str) or not DATE_RE.fullmatch(anchor):
            raise ValueError("anchor: date expected")
        date.fromisoformat(anchor)  # ValueError for an impossible date
    if upcoming is not None and not _epoch(upcoming):
        raise ValueError("next: time expected")
    if last is not None and not (isinstance(last, dict) and (last.get("at") is None or _epoch(last.get("at")))):
        raise ValueError("last: object expected")
    paused = {"paused": "keys"} if item.get("paused") == "keys" and not clean["on"] else {}
    return {"id": item["id"], **clean, "anchor": anchor, "next": upcoming, "last": last, **paused}


def check_plan(plan: object) -> bool:
    """True for a usable scheduled installation read from state.json ("planned" of a
    device: time "at" as epoch, SHA-256 as text, time "on" it was planned as epoch or
    missing)."""
    return (
        isinstance(plan, dict) and _epoch(plan.get("at")) and isinstance(plan.get("sha256"), str)
        and (plan.get("on") is None or _epoch(plan.get("on")))
    )


def new_id(taken: set[str]) -> str:
    """Random ID of a new schedule that no other schedule has."""
    while True:
        sid = secrets.token_hex(6)
        if sid not in taken:
            return sid


def anchor_for(clock: str, now: float, tz: tzinfo) -> str:
    """Anchor of "every n days": the next date the clock time is reached (today if it
    is still ahead, else tomorrow)."""
    today = datetime.fromtimestamp(now, tz).date()
    first = today if instant(today, clock, tz) > now else today + timedelta(days=1)
    return first.isoformat()


def next_run(item: dict[str, Any], after: float, tz: tzinfo) -> float | None:
    """Epoch of the first run of a schedule strictly after `after`; None while it is off.
    Clock times follow the local time of Home Assistant across DST changes like the
    check schedule (see the module text)."""
    if not item.get("on"):
        return None
    clock, repeat = str(item["time"]), item["repeat"]
    start = datetime.fromtimestamp(after, tz).date()
    if repeat["kind"] == "every":
        anchor = date.fromisoformat(str(item.get("anchor") or anchor_for(clock, after, tz)))
        n = int(repeat["n"])
        k = max(0, (start - anchor).days // n)
        while True:
            day = anchor + timedelta(days=k * n)
            ts = instant(day, clock, tz)
            if ts > after:
                return ts
            k += 1
    days = set(range(7)) if repeat["kind"] == "daily" else set(repeat["days"])
    for offset in range(8):
        day = start + timedelta(days=offset)
        if day.weekday() in days:
            ts = instant(day, clock, tz)
            if ts > after:
                return ts
    return None  # unreachable: every weekday occurs within 8 days


def repeat_text(item: dict[str, Any]) -> str:
    """Repeat rule and time for the log ("Daily · 04:00", "Mon, Thu · 05:00")."""
    repeat = item["repeat"]
    if repeat["kind"] == "daily":
        rule = "Daily"
    elif repeat["kind"] == "every":
        rule = f"Every {repeat['n']} days"
    else:
        rule = ", ".join(WEEKDAYS[d] for d in repeat["days"])
    return f"{rule} · {item['time']}"


def changes(old: dict[str, Any], new: dict[str, Any], names: dict[str, str]) -> list[str]:
    """Readable list of the changed fields of a schedule (log entry "changed")."""
    found = []
    if old.get("name") != new["name"]:
        found.append(f"Name: {old.get('name')} → {new['name']}")
    if old.get("on") != new["on"]:
        found.append("Switched on" if new["on"] else "Switched off")
    if old.get("action") != new["action"]:
        found.append(f"Action: {ACTIONS.get(old.get('action') or '', '–')} → {ACTIONS[new['action']]}")
    if old.get("pause") != new["pause"] and new["action"] == "restart":
        found.append(f"Pause: {old.get('pause')} s → {new['pause']} s")
    if new["action"] == "backup" and (old.get("backup_type") or "app") != new["backup_type"]:
        before = BACKUP_TYPES.get(old.get("backup_type") or "app", "–")
        found.append(f"Backup type: {before} → {BACKUP_TYPES[new['backup_type']]}")
    if old.get("time") != new["time"] or old.get("repeat") != new["repeat"]:
        found.append(f"Repeat: {repeat_text(old)} → {repeat_text(new)}")
    if old.get("devices") != new["devices"]:
        found.append(f"Devices: {devices_text(old.get('devices'), names)} → {devices_text(new['devices'], names)}")
    return found


def devices_text(devices: object, names: dict[str, str]) -> str:
    """"All Shellys", "Areas: …", the device names (at most three, then the count) or
    "No device"."""
    if devices == "all":
        return "All Shellys"
    if isinstance(devices, dict):
        areas = [a or "Without area" for a in devices.get("areas") or []]
        return "Areas: " + ", ".join(areas[:3]) + (f" and {len(areas) - 3} more" if len(areas) > 3 else "")
    ids = devices if isinstance(devices, list) else []
    if not ids:
        return "No device"  # all devices of the schedule were removed from the list
    shown = [names.get(i, "?") for i in ids[:3]]
    more = len(ids) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")
