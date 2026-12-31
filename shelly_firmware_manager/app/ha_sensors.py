"""Sensors of the app in Home Assistant (options ha_sensors and ha_sensor_details): the states
of the three entities, built from rows the caller prepares (pure functions, no I/O).

main.run_ha_sensors writes them through the Core API of the Supervisor proxy
(POST /core/api/states/<entity_id>) and removes them when the option is turned off;
main.run_ha_events listens for the events CHECK_EVENT, INSTALL_EVENT and STARTED_EVENT. A sensor never
holds an IP address, a MAC address, a device ID or a message text: the input rows carry
only the name, the section, the hold and the two versions of a device."""

import json
import unicodedata
from datetime import UTC, datetime
from typing import Any

# Entity IDs (fixed; shown in the Settings tab and in DOCS.md)
SENSOR_UPDATES = "sensor.shelly_firmware_manager_updates"
SENSOR_LAST_CHECK = "sensor.shelly_firmware_manager_last_check"
SENSOR_BUSY = "binary_sensor.shelly_firmware_manager_busy"
ENTITIES = (SENSOR_UPDATES, SENSOR_LAST_CHECK, SENSOR_BUSY)
# Event an automation fires to start a check of all devices (never an installation)
CHECK_EVENT = "shelly_firmware_manager_check"
# Event an automation fires to install the updates that are ready (only with the option
# ha_install_event, see manager_installs.Installs.install_from_ha)
INSTALL_EVENT = "shelly_firmware_manager_install"
# Event of Home Assistant after its start: the states written before are gone, so they are written anew
STARTED_EVENT = "homeassistant_started"
# Shortest time between two checks started by CHECK_EVENT, and between two starts of
# installations by INSTALL_EVENT (seconds; each event has its own cooldown)
COOLDOWN_S = 900
# The states are written again after this time (seconds), also when nothing changed
REFRESH_S = 300
# Largest size (bytes of the JSON) of the attribute devices of the update sensor
DETAILS_MAX = 16000
# User of the activity log entries of checks and installations started by an event
HA_USER = "Home Assistant"
# Longest device name and version text taken into a sensor (characters)
TEXT_MAX = 64
# Values of the attribute activity of the busy sensor
ACTIVITY_CHECK = "check"
ACTIVITY_INSTALL = "install"
ACTIVITY_DOWNGRADE = "downgrade"
# Sections of the device list the update sensor counts (manager_core.SECTION_*)
SECTION_UPDATES = "updates"
SECTION_BETA = "beta"
SECTION_ATTENTION = "attention"
# Icon of both sensors with a state of their own (the busy sensor uses the icon of its device class)
ICON = "mdi:update"


def _text(value: object) -> str | None:
    """A device name or version as a sensor shows it: a string clipped to TEXT_MAX characters
    without control and format characters; None for anything else (missing)."""
    if not isinstance(value, str):
        return None
    cleaned = "".join(c for c in value if unicodedata.category(c)[0] != "C" and c not in "\u2028\u2029")
    return cleaned[:TEXT_MAX]


def _iso(ts: int | None) -> str | None:
    """ISO 8601 time in UTC (seconds) of a Unix time, None for None."""
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _json_size(value: object) -> int:
    """Bytes of the compact UTF-8 JSON of value (as Home Assistant stores an attribute)."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def details_list(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The attribute devices of the update sensor: name, installed and available version of
    the counted rows, sorted by name (case-insensitively); the last entries are dropped until
    the JSON of the list is at most DETAILS_MAX bytes."""
    entries = sorted(
        ({"name": _text(row.get("name")) or "", "installed": _text(row.get("installed")),
          "available": _text(row.get("available"))} for row in rows),
        key=lambda entry: (str(entry["name"]).casefold(), str(entry["name"])),
    )  # fmt: skip
    size = 2  # the brackets of the list
    kept: list[dict[str, Any]] = []
    for entry in entries:
        added = _json_size(entry) + (1 if kept else 0)  # the comma before every entry but the first
        if size + added > DETAILS_MAX:
            break
        kept.append(entry)
        size += added
    return kept


def counted_update(row: dict[str, Any]) -> bool:
    """True if the update sensor counts the device of this row (see build_states): a stable
    update offered now (section updates, not held). The install event uses the same rule."""
    return row.get("section") == SECTION_UPDATES and not row.get("held")


def build_states(
    devices: list[dict[str, Any]],
    *,
    last_full_check: int | None,
    last_attempt: int | None,
    failed: bool,
    activity: str | None,
    details: bool,
) -> dict[str, dict[str, Any]]:
    """States of the three entities: {entity_id: {"state": str, "attributes": {...}}}.

    devices: one row per device, prepared by the caller: {"name", "section" (shown section),
    "held" (an update held back by offer_after_days), "installed", "available"}.
    last_full_check: time of the last full check that ran through (None: never);
    last_attempt: end of the last full check (also a failed or cancelled one; None: never);
    failed: that check failed.
    activity: see activity_of. details: the update sensor lists its devices (attribute devices).

    The update sensor counts the stable updates offered now (counted_update);
    beta_updates the offered beta versions (not held), errors the devices that need attention."""
    counted = [row for row in devices if counted_update(row)]
    updates: dict[str, Any] = {
        "beta_updates": sum(1 for row in devices if row.get("section") == SECTION_BETA and not row.get("held")),
        "errors": sum(1 for row in devices if row.get("section") == SECTION_ATTENTION),
        "friendly_name": "Shelly Firmware Manager updates",
        "icon": ICON,
    }
    if details:
        updates["devices"] = details_list(counted)
    return {
        SENSOR_UPDATES: {"state": str(len(counted)), "attributes": updates},
        SENSOR_LAST_CHECK: {
            "state": _iso(last_full_check) or "unknown",
            "attributes": {
                "device_class": "timestamp",
                "last_attempt": _iso(last_attempt),
                "failed": failed,
                "friendly_name": "Shelly Firmware Manager last check",
                "icon": ICON,
            },
        },
        SENSOR_BUSY: {
            "state": "on" if activity else "off",
            "attributes": {
                "activity": activity,
                "device_class": "running",
                "friendly_name": "Shelly Firmware Manager busy",
            },
        },
    }


def activity_of(checking: bool, device_checks: bool, installing: list[dict[str, Any]]) -> str | None:
    """Attribute activity of the busy sensor: "check" while the full check or single-device
    checks run (checking, device_checks), else "downgrade" while an installing device (its
    stored entry) runs a downgrade (marker downgrade), else "install" while any device is
    installed (also waiting for its turn); None while nothing runs."""
    if checking or device_checks:
        return ACTIVITY_CHECK
    if any(dev.get("downgrade") for dev in installing):
        return ACTIVITY_DOWNGRADE
    return ACTIVITY_INSTALL if installing else None
