"""Activity log of the app (Logs tab), stored only in /data/events.json.

Recorded: checks, firmware downloads and uploads, installations and downgrades that
were actually started, deleted firmware, setting changes on Shellys, per-device password
changes (set / removed / test failed), app option changes, schedules (created, changed,
deleted, every run or missed run), scheduled installations and the backups of device
settings (stored, removed, restored, downloaded, imported), default configurations of
devices and certificates of Shellys reached over HTTPS (trusted, created by this app,
removed; fingerprints shortened, never a key). Not recorded: approvals that never started,
restarts outside a schedule run, anything secret (passwords and hashes never reach this
module; for secret options only the key is logged).
Retention: entries older than retention_days and beyond max_entries are dropped.

Storage: JSON Lines – one entry per line, a new entry is appended, so adding
an entry does not rewrite the whole log. The file is rewritten (atomically) only
when the dropped entries on disk exceed COMPACT_SLACK lines, at start after a trim,
and once to convert the JSON array written by 3.0.0. A damaged line (e.g. a write cut
off by a power loss), an entry without a numeric time and one whose fields have another
type than the app writes (see _well_formed; with a warning) are skipped.

Severity: every new entry carries "severity" = success | warning | error.
Historic entries without it are never rewritten; readers derive it from "ok".

Default configurations: entries of older versions logged them with the kind "backup";
they get the kind "config" at the first start (the file is rewritten once).

Deleting: every entry carries a random "id" (entries of older versions get one
at the first start, the file is rewritten once). An administrator can delete a single entry
or the whole log in the Logs tab; clearing the log leaves one entry that names who
cleared it.
"""

import json
import logging
import re
import secrets
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import data_paths
from shelly import clip, parse_json, usable_time

log = logging.getLogger("sfm.events")

# "setting": a settings change of one device, or (event "run") one setting changed on
# multiple devices in one step with a finding per device (DeviceSettings.set_settings);
# "log": the log itself was cleared (see EventLog.clear); "store": firmware files read
# back from the disk at the start (FirmwareStore.adopt_files); "device": a removed
# device was removed from the list (DeviceSettings.forget_device) or its beta version
# withdrawn; "schedule": schedules of the Schedules tab (see manager_schedules); "backup":
# backups of the device settings (stored, removed, restored, downloaded, imported);
# "config": default configurations of devices (set, replaced, removed, stored passwords
# deleted; see manager_backups); "connection": a connection test of the download server
# (see manager_installs)
KINDS = (
    "check", "download", "upload", "install", "delete", "setting", "password", "options", "log", "export", "import",
    "setup", "store", "device", "schedule", "backup", "config", "connection",
)
# Events of default configurations that older versions logged with the kind "backup" (moved to "config" when read)
CONFIG_EVENTS = frozenset(
    {"default_set", "default_failed", "default_removed", "default_remove_failed", "default_passwords_deleted"}
)
ENTRY_ID_RE = re.compile(r"^[0-9a-f]{12}$")  # "id" of an entry, also checked for IDs from the URL
SEVERITIES = ("success", "warning", "error")  # ordered from lowest to highest
COMPACT_SLACK = 200  # dropped lines tolerated in the file before it is rewritten


def worst(*severities: str) -> str:
    """Highest of the given severities (aggregation for one log entry)."""
    return max(severities, key=SEVERITIES.index, default="success")


def _line(entry: dict[str, Any]) -> str:
    """One entry as a JSON line (compact, ASCII-safe)."""
    return json.dumps(entry, separators=(",", ":")) + "\n"


def severity_of_entry(entry: dict[str, Any]) -> str:
    """Severity of an entry; a historic entry without one is an error only if "ok" is False."""
    severity = entry.get("severity")
    return str(severity) if severity in SEVERITIES else ("success" if entry.get("ok", True) else "error")


def _has_time(entry: dict[str, Any]) -> bool:
    """True if the entry carries a usable time "ts" (the retention compares it, the UI
    shows it): finite and in range (usable_time)."""
    return usable_time(entry.get("ts"))


# Fields of an entry that are lists whenever they are present (the Logs tab and the text of
# "Details for a bug ticket" go through them)
LIST_FIELDS = (
    "adopted", "changed_keys", "conflicts_list", "findings", "ignored", "left_out", "released", "restored",
    "scripts_stopped",
)


def _well_formed(entry: dict[str, Any]) -> bool:
    """True if the fields the app and the Logs tab read have their type: "event" a text and
    every field of LIST_FIELDS a list (each one may be missing). An entry of another shape
    (e.g. a file edited by hand) would break every reading of the log."""
    event = entry.get("event")
    return (event is None or isinstance(event, str)) and all(
        isinstance(entry[name], list) for name in LIST_FIELDS if entry.get(name) is not None
    )


class EventLog:
    """Log entries with time and size based retention; new entries are appended, single
    entries or the whole log can be deleted by an administrator."""

    def __init__(self, path: Path, retention_days: int = 90, max_entries: int = 1000) -> None:
        """Load stored entries; missing or broken file = empty log."""
        self.path = path
        self.retention_s = int(retention_days) * 86400
        self.max_entries = int(max_entries)
        self.entries: list[dict[str, Any]] = []
        self._lines = 0  # lines in the file (kept and already dropped entries)
        rewrite = False
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            text = ""
        except (OSError, UnicodeDecodeError) as err:
            log.warning("Log file unreadable, starting a new one: %s", err)
            text, rewrite = "", True
        if text.lstrip().startswith("["):  # JSON array of 3.0.0: convert once
            try:
                data: Any = parse_json(text, finite=True)
            except ValueError as err:
                log.warning("Log file unreadable, starting a new one: %s", err)
                data = []
            rows: list[Any] = data if isinstance(data, list) else []
            rewrite = True
        else:
            rows = []
            for raw in text.splitlines():
                self._lines += 1
                try:
                    rows.append(parse_json(raw, finite=True))
                except ValueError:
                    rewrite = True  # damaged line: dropped by the next rewrite
        self.entries = [e for e in rows if isinstance(e, dict) and e.get("kind") in KINDS and _has_time(e)]
        damaged = [e for e in self.entries if not _well_formed(e)]
        if damaged:
            log.warning("%d damaged log entries dropped (fields of another type)", len(damaged))
            self.entries = [e for e in self.entries if _well_formed(e)]
        for entry in self.entries:  # entries written before 3.1.1 (or with a damaged ID)
            if not ENTRY_ID_RE.fullmatch(str(entry.get("id") or "")):
                entry["id"] = secrets.token_hex(6)
                rewrite = True
            # default configuration logged by an older version
            if entry["kind"] == "backup" and entry.get("event") in CONFIG_EVENTS:
                entry["kind"] = "config"
                rewrite = True
        if self._prune() or rewrite or len(self.entries) != self._lines:
            self._compact()

    def add(self, kind: str, ok: bool = True, severity: str | None = None, **fields: Any) -> dict[str, Any]:
        """Append an entry (kind from KINDS) and persist it at once (one line).

        severity defaults to "success"/"error" from ok; "ok" is kept for the
        legacy readers and is False only for errors."""
        severity = severity if severity in SEVERITIES else ("success" if ok else "error")
        entry: dict[str, Any] = {
            "id": secrets.token_hex(6),
            "ts": int(time.time()),
            "kind": kind,
            "ok": severity != "error",
            "severity": severity,
        }
        entry.update({k: v for k, v in fields.items() if v is not None})
        self.entries.append(entry)
        self._prune()
        if self._lines + 1 - len(self.entries) > COMPACT_SLACK:
            self._compact()  # contains the new entry
            return entry
        try:  # a full disk must not break a check or installation
            with self.path.open("a") as handle:
                handle.write(_line(entry))
            self._lines += 1
        except OSError as err:
            log.warning("Log could not be written: %s", err)
        return entry

    def latest(self, severity: str | None = None) -> int:
        """Mark of the newest entry for the UI (reload of the Logs tab, unread
        entries): its time in seconds × 1000 plus the number of entries written in that
        same second up to it, so it grows with every new entry, also within one second.
        severity: the mark of the newest entry of this severity instead (unread dot of
        the Logs tab: errors only) – the value latest() had when that entry was
        written. 0 if there is no such entry."""
        for index in range(len(self.entries) - 1, -1, -1):
            if severity is None or severity_of_entry(self.entries[index]) == severity:
                break
        else:
            return 0
        ts = int(self.entries[index].get("ts", 0))
        same = 0
        while index - same >= 0 and int(self.entries[index - same].get("ts", 0)) == ts:
            same += 1
        return ts * 1000 + min(same, 999)

    def list(self) -> list[dict[str, Any]]:
        """All entries, newest first (the UI groups them by day)."""
        return self.entries[::-1]

    def remove(self, entry_id: str) -> bool:
        """Delete the entry with this ID. False if there is none (anymore)."""
        kept = [e for e in self.entries if e.get("id") != entry_id]
        if len(kept) == len(self.entries):
            return False
        self.entries = kept
        self._compact()
        return True

    def clear(self, user: str) -> int:
        """Delete all entries and record who did it – this one entry stays,
        so an emptied log is never silent. Returns the number of deleted entries."""
        count = len(self.entries)
        self.entries = []
        self._compact()
        self.add("log", action="cleared", entries=count, user=user)
        return count

    def _prune(self) -> bool:
        """Apply the retention rules; True if something was removed."""
        before = len(self.entries)
        limit = time.time() - self.retention_s
        self.entries = [e for e in self.entries if e.get("ts", 0) >= limit][-self.max_entries :]
        return len(self.entries) != before

    def _compact(self) -> None:
        """Rewrite the file with the kept entries (temporary file, then rename)."""
        try:
            data_paths.write_atomic(self.path, "".join(_line(e) for e in self.entries).encode(), durable=False)
        except OSError as err:
            log.warning("Log could not be written: %s", err)
            return
        self._lines = len(self.entries)


def user_from(headers: Mapping[str, str]) -> str:
    """Name of the logged-in HA user from the Ingress headers (display name first).
    Control characters are removed; the value is limited to 64 characters."""
    name = headers.get("X-Remote-User-Display-Name") or headers.get("X-Remote-User-Name") or "unknown"
    return clip("".join(c for c in name if c.isprintable()), 64) or "unknown"
