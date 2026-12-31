"""Manager, layer 5 of 9: backups of the device settings – storing them (by hand, before
an installation, by a schedule), listing, restoring, download and import.

A backup belongs to a device by its MAC address (backup_store holds the encrypted
files); what is read from a device, compared and written back is shelly_backup.
Stored backups are encrypted with the key of this app. A downloaded file is encrypted
with a password generated for it, which is returned once and kept nowhere.

Restoring changes a device, so it is narrow on purpose: one restore at a time, only to
the device the backup was made on (MAC address and model are read from the device),
always after a new backup of the current settings ("Before restore"), and the network
settings only if the request names and acknowledges them. While it runs the device is
neither checked nor installed nor changed otherwise (self.restoring).

Never part of an answer or the log: the settings themselves, except the differences
the restore dialog lists (password fields are no part of a backup; a secret written
into a script or a webhook or action URL is, see shelly_backup).

Device backups (kind "native", see shelly_backup): the device makes a complete backup of
itself while it restarts, encrypted with a key only it creates. Chosen per "Back up now",
per single device and per schedule; a device that cannot do one (sure detection only:
Gen2+, no battery device, firmware 2.2.0 or later, Sys.CreateBackup listed) gets an app
backup without a restart instead. While the device makes its backup it counts as
restarting (no check, installation or change meanwhile); BACKUP_PARALLEL devices are
read at the same time, the option "Devices backed up at the same time" limits the device
backups. The key is either stored (option "Store keys of device backups", encrypted,
credentials.BackupKeys; shown on request) or handed out after a run of "Back up now"
(take_run_keys) and kept in memory only until its result dialog confirms the keys as saved
(clear_backup_run); it never enters the state, the log, the disk or another answer.
Restoring a device backup (also to another device of the same model): app backup
"Before restore", upload, Sys.RestoreBackup with the key – the device erases its file
system and restarts.

Default configurations (the copy of its whole setup a device keeps on itself, see
shelly_backup): set or replaced per device from its dialog, or for several devices by a run
of default configurations (button "Set default config" of the Backups tab, route type
default_config: KIND_DEFAULT_CONFIG, while "Manage default configurations" is on): one
device after the other, each restarts once; devices without one get the password
typed for the run, devices with one are replaced with their stored password. The password
of the run stays in memory only until the run ends – never in the state, the log or an
answer; nothing is stored in this app but, while passwords are stored, the password.
"""

import asyncio
import contextlib
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp
import backup_store
import shelly
import shelly_backup
import store_transfer
import timetable
from backup_store import BackupError, normalize_mac
from credentials import validate_password
from events import worst
from manager_core import (
    BLOCK_BACKUP_RUN,
    BLOCK_CERTIFICATE,
    BLOCK_RESTORING,
    BLOCK_SCANNING,
    BLOCK_SCHEDULE,
    BLOCKER_TEXTS,
    CERTIFICATE_ERRORS,
    STATUS_ERROR,
    STATUS_INSTALLING,
    Device,
    answers_other,
    first_request,
    needs_review,
    refuse_other,
    severity_of,
    unexpected_text,
    unreachable,
)
from manager_devices import DeviceSettings
from shelly import ANOTHER_SHELLY, AuthBlockedError, AuthError, OtherDeviceError, ShellyError, clip, error_text

log = logging.getLogger("sfm.manager")

BACKUP_PARALLEL = 4  # devices read at the same time by "Back up now" and by a schedule run

# Longest time one device may take in a run of "Back up now" or a schedule (its waits for a
# free slot not counted), for the reading of every app backup (also "Back up now" for one
# device, the backups before an installation and before a restore) and for the upload of a
# device backup to restore: far above a device backup (restart, up to 2 minutes of waiting,
# download) and the reading of a slow device, so that one device cannot hold a run, an
# installation or a restore
DEVICE_RUN_S = 600

# A device that did not finish its backup within DEVICE_RUN_S (result of the run, dialog, log)
DEVICE_RUN_SLOW = "The device did not finish within 10 minutes – nothing was stored"
# A device that did not take the upload of a device backup within DEVICE_RUN_S (result of the restore, log)
UPLOAD_SLOW = "The device did not take the device backup within 10 minutes – nothing was restored"

DOWNLOAD_TTL_S = 600  # a prepared download must be fetched within 10 min
# Refusal of the download of an unknown or expired token, or of a used one (sent completely more than
# manager_core.DOWNLOAD_GRACE_S before, or its requests used up: manager_core.DOWNLOAD_REQUESTS)
# (also its status, see web_base.DownloadStatus)
DOWNLOAD_EXPIRED = "Download expired – please start it again"

IMPORT_TTL_S = 900  # a staged backup file that is not imported within 15 min is dropped

# Start of a ZIP file (local file header): an imported file that starts with it is taken as a
# device backup (the ZIP file a Shelly writes), every other one as a backup file of this app
ZIP_SIGNATURE = b"PK\x03\x04"

AFTER_UPDATE_WAIT_S = 15  # comparison after an update: wait until the scripts of the device run again
LOG_CHANGED_ROWS = 10  # comparison after an update: names of changed settings kept in its log entry

APP_USER = "App"  # user of what the app does by itself (retention), in the log

DEFAULT_CONFIG_RECHECK_S = 10  # a default configuration whose restart failed: its device is checked after this wait
# Longest wait of a scheduled check for those checks of single devices (the wait plus the check itself)
RECHECK_WAIT_S = DEFAULT_CONFIG_RECHECK_S + 120
DEFAULT_CONFIG_CLIENT_RE = re.compile(r"^[0-9a-f]{32}$")  # random ID of the browser that set a default configuration

# Why a device has no backup (shown in the card "No Backup"; see Backups._no_backup)
NONE_REMOVED = "removed"  # removed from Home Assistant: not backed up any more
NONE_PASSWORD = "password"  # noqa: S105 – a reason, not a password: protected, and its password is not stored
NONE_ASLEEP = "asleep"  # battery device that did not answer
NONE_UNREACHABLE = "unreachable"  # did not answer at the last attempt
NONE_FAILED = "failed"  # the last attempt failed for another reason (see its message)

# Result of one device of a run (see Backups._backup_result)
RESULT_STORED = "stored"
RESULT_UNCHANGED = "unchanged"  # nothing changed since its newest backup (schedule runs only)
RESULT_ASLEEP = "asleep"
RESULT_UNREACHABLE = "unreachable"
RESULT_REFUSED = "refused"

# Kinds of a backup as a run or a schedule asks for them ("Backup type")
BACKUP_TYPES = (backup_store.KIND_APP, backup_store.KIND_NATIVE)
# Run of default configurations (button "Set default config"; route type default_config; never of a
# schedule): the default configuration of each chosen device
KIND_DEFAULT_CONFIG = "default_config"
# Types of a run for several devices (backup runs and the run of default configurations)
RUN_TYPES = (*BACKUP_TYPES, KIND_DEFAULT_CONFIG)
# Refusals of a run with an unknown type, and of a run of default configurations without a list of devices
TYPE_EXPECTED = 'type: "app", "native" or "default_config" expected'
DEVICE_IDS_EXPECTED = "devices: a list of device IDs expected"

# Result of a device of a run of default configurations (backup_job "results")
DEFAULT_RESULT_SET = "set"
DEFAULT_RESULT_REPLACED = "replaced"
DEFAULT_RESULT_FAILED = "failed"
DEFAULT_RESULT_SKIPPED = "skipped"

# Why a device of a run of device backups got an app backup instead (result "fallback")
FALLBACK_GEN1 = "gen1"
FALLBACK_BATTERY = "battery"
FALLBACK_UNSUPPORTED = "unsupported"

# Last step of a device backup (after the steps of shelly_backup): storing it in the app
STEP_STORE = "store"

# A schedule of device backups while the keys are not stored (it is paused, see Schedules)
NO_KEYS_TEXT = "No device backup without stored keys"
# Refusal of fetching the keys of a run when no run is kept (confirmed as saved already, or the app restarted)
NO_KEYS_WAITING = "No keys are waiting – they were already confirmed as saved, or the app was restarted"

# The key of a device backup could not be stored: the backup is discarded (it could not be restored)
PASSWORD_RUNNING = "A password action is running on this Shelly – please try again afterwards"  # noqa: S105

KEY_NOT_STORED = "The key of the device backup could not be stored – the backup was discarded"

# Keys of device backups of the last run that the result dialog has not shown with the tick
# "I have saved the key(s)" yet: no new run starts and nothing else discards them
KEYS_WAITING = (
    "The keys of the last device backups are not saved yet – open the result of the run (Backups & Config tab) and save"
    " them"
)

REMOVED_TEXT = "Removed from Home Assistant – not backed up any more"
# Refusals of the target device of a restore (dialog, API): a device backup goes to its own device or to another
# listed device of its model that can restore device backups; an app backup only to its own device
TARGET_INVALID = "target: a listed device expected"
TARGET_MISSING = "Choose the device to restore the device backup to"
TARGET_APP_OWN = "An app backup is restored only to the device it was made on"
TARGET_REMOVED = "Removed from Home Assistant – no backup is restored to it"
TARGET_OTHER_MODEL = "This device is of another model – a device backup is restored only to a device of its model"
TARGET_UNSUPPORTED = "This device cannot restore a device backup"
TARGET_FOREIGN = "Another device answers at the address of this device – run “Check now”, then choose the device again"
# Another device answers at the address of the device a running restore goes to (dialog, log)
OTHER_NOT_RESTORED = "Another device answers at the address – nothing was restored"
# Refusals of a default configuration (dialog, API)
DEFAULT_CONFIG_OFF = (
    "Default configurations are not managed – switch on “Manage default configurations” (Settings → Backups)"
)
DEFAULT_CONFIG_REMOVED = "Removed from Home Assistant – its default configuration cannot be changed here"
DEFAULT_CONFIG_BUSY = "A default configuration is being changed – please try again afterwards"
DEFAULT_CONFIG_UNKNOWN = "The status of the default configuration is not known yet – check first"
# A device of a run of default configurations whose default configuration is set while its password is not stored
DEFAULT_CONFIG_NO_PASSWORD = (
    "Set – its password is not stored in this app; replace it in the dialog of the device"  # noqa: S105 – a message
)
# Refusals of the request of a default configuration: the tick is missing, or a password for a new one
DEFAULT_NOT_ACKNOWLEDGED = "Restart and factory reset not acknowledged"
DEFAULT_PASSWORD_MISSING = "Enter the password of the default configuration"  # noqa: S105 – a message

WRONG_FILE_PASSWORD = "Wrong password, or the file was changed since the download"  # noqa: S105 – a message

# The file of a backup names another backup, device, model or kind than its list entry (restore)
SEALED_MISMATCH = "The backup file does not match its entry in the list – nothing was restored"

# A device backup whose archive or target device does not name its model (restore)
MODEL_UNKNOWN = "The model of the device backup or of the device is not known – nothing was restored"

# A device backup whose archive names another model or app than the target device (restore)
OTHER_MODEL = "The device backup belongs to another model ({model}) – nothing was restored"

# Fields of a backup the list entry and the sealed meta data of its file must agree on (restore)
SEALED_FIELDS = ("id", "mac", "gen", "model", "kind")

# A restore the app stopped before its result (log entry; the device may be partly written)
RESTORE_STOPPED = "The app stopped during the restore – check the device"

# Another Shelly answers at the address of the device to back up: nothing is read from it
OTHER_SHELLY_NOT_STORED = f"{ANOTHER_SHELLY} – no backup was stored"

# A backup whose content is nested too deeply to be compared (preview of a restore)
TOO_DEEP = "The backup cannot be compared: its content is nested too deeply"

# An app backup whose content is not shaped like one (shelly_backup.well_formed; e.g. a
# damaged file imported earlier): refused by the preview and the restore before any change
NOT_WELL_FORMED = "The backup cannot be compared or restored: its content is damaged"

ENTRY_VIEW = ("id", "at", "reason", "kind", "note", "fw", "size", "parts", "kept", "imported")


def _failure_text(err: BaseException) -> str:
    """Message of a failed backup or restore for the dialog and the log."""
    text = error_text(err, 300) or type(err).__name__
    return f"Device not reachable: {text}" if unreachable(err) else text


def _file_name(dev: Device, entry: dict[str, Any], day: str) -> str:
    """Name of a downloaded backup file: backup-<Shelly name>-<date>.sfmb (a device
    backup: device-backup-<Shelly name>-<date>.zip, the archive of the device)."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(dev.get("shelly_name") or dev.get("name") or entry["mac"]))
    name = name.strip("_")[:48] or entry["mac"]
    if entry.get("kind") == backup_store.KIND_NATIVE:
        return f"device-backup-{name}-{day}.zip"
    return f"backup-{name}-{day}{backup_store.EXTENSION}"


class _UnexpectedAnswer(ShellyError):
    """A device answered in a shape no code path expects (logged with its traceback):
    an error in the log, not a warning."""


class _TooSlow(ShellyError):
    """A device did not finish its backup within DEVICE_RUN_S: an error in the log."""


class _NotChecked(ShellyError):
    """The device of a run has no address or generation yet: no check succeeded."""


def _failure_severity(err: BaseException, dev: Device) -> str:
    """Log severity of a backup that was not stored: an unexpected answer and a
    device that took too long are an error; a device that did not answer is an error, a battery device a warning (it
    sleeps); a device never checked successfully keeps the rating of its last check
    (error only if that check rated it an error); anything else as severity_of."""
    if isinstance(err, (_UnexpectedAnswer, _TooSlow)):
        return "error"
    if unreachable(err):
        return "warning" if dev.get("battery") is True else "error"
    if isinstance(err, _NotChecked):
        return "error" if dev.get("status") == STATUS_ERROR and dev.get("error_level") == "error" else "warning"
    return severity_of(err)


class Backups(DeviceSettings):
    """Backups of the device settings."""

    # Password typed for a run of default configurations (KIND_DEFAULT_CONFIG): in memory from
    # reserve_backup_run until the run ends, never in the state, the log or an answer
    _run_password: str | None = None

    # ------------------------------------------------------------------------------------ Storing a backup

    def _target(self, device_id: str, dev: Device) -> shelly_backup.Target:
        """The device as shelly_backup reaches it."""
        return shelly_backup.Target(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))

    def _backup_device(self, device_id: str) -> Device:
        """Device that may be backed up now (see _settings_device); a device removed
        from Home Assistant is not backed up any more."""
        dev = self._settings_device(device_id)
        if dev.get("removed"):
            raise ShellyError(REMOVED_TEXT)
        return dev

    async def _identity(self, device_id: str, dev: Device) -> tuple[dict[str, Any], str]:
        """(device_info, MAC address) of the device to back up. Refused if another Shelly
        answers at the address of the device (another MAC address than the known one – of
        the device registry noted at the last check, else the stored one –, or another
        generation, see refuse_other), already at its /shelly answer, before any
        credentials are sent."""
        try:
            auth_for = self._auth_for(device_id)
            info = await shelly.device_info(
                self.session, dev["origin"], auth_for, lambda gen, _id, mac: refuse_other(dev, gen, mac)
            )
            mac = normalize_mac(info.get("mac"))
            if mac is None:
                raise ShellyError("The device reported no MAC address")
            refuse_other(dev, info.get("gen"), mac)
        except OtherDeviceError:
            raise OtherDeviceError(OTHER_SHELLY_NOT_STORED) from None
        self._pin_accepted(dev)
        return info, mac

    async def _read_backup(self, device_id: str, dev: Device) -> tuple[dict[str, Any], dict[str, Any]]:
        """Read the identity and everything a backup holds from the device:
        (meta without ID, time and reason; data). Refused if another Shelly answers at
        the address of the device (see _identity)."""
        info, mac = await self._identity(device_id, dev)
        gen = int(info["gen"])
        target = shelly_backup.Target(self.session, gen, dev["origin"], self._auth(device_id, dev))
        data = await shelly_backup.read(target)
        data["protected"] = info.get("auth_enabled")  # compared at a restore, never written
        meta = {
            "mac": mac,
            "gen": gen,
            "device": dev.get("name"),
            "model": info.get("model"),
            "type": info.get("type"),
            "fw": info.get("version"),
            "parts": shelly_backup.summary(gen, data),
            "digest": shelly_backup.digest(gen, data),
        }
        return meta, data

    async def _backup(
        self,
        device_id: str,
        dev: Device,
        reason: str,
        note: str | None = None,
        user: str = "unknown",
        only_changed: bool = False,
        log_entry: bool = True,
        spare: str | None = None,
    ) -> dict[str, Any] | None:
        """Read the settings of a device and store them as a backup; then the
        retention of this device is applied (the newest backup_keep that are not
        marked as kept stay). Returns the entry of the new backup – None if
        only_changed is set and the device reports the same settings as in its newest
        backup. A failure is noted on the device (backup_failed), logged (unless
        log_entry is False: a run over several devices writes one entry for all of
        them) and raised. A device that is not read within DEVICE_RUN_S (e.g. one that
        answers ever so slowly) is stopped and fails with DEVICE_RUN_SLOW, so it cannot
        hold an installation or a restore that waits for its backup. The retention never
        removes the backup with the ID spare (the one being restored). No guard here: the
        callers decide whether the device may be read now."""
        name = dev.get("name")
        limit = asyncio.timeout(DEVICE_RUN_S)
        try:
            try:
                async with limit:
                    meta, data = await self._read_backup(device_id, dev)
            except TimeoutError:
                if not limit.expired():
                    raise  # a request to the device: noted below like any other
                raise _TooSlow(DEVICE_RUN_SLOW) from None
            newest = next(iter(self.backups.of(meta["mac"])), None)
            if only_changed and newest is not None and newest["digest"] == meta["digest"]:
                if dev.pop("backup_failed", None) is not None:
                    self.save()
                return None
            meta.update(id=secrets.token_hex(8), at=int(time.time()), reason=reason, note=note)
            entry = self.backups.add(meta, data)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)  # a certificate that needs a review: keep the presented one
            severity = _failure_severity(err, dev)
            self._backup_failed(dev, reason, note, user, err, _failure_text(err), severity, log_entry)
            raise
        except Exception as err:
            # An answer of an unexpected shape: no backup of this device, the others go on
            log.exception("%s: unexpected error while backing up the settings", name)
            text = unexpected_text(err)
            self._backup_failed(dev, reason, note, user, err, text, "error", log_entry)
            raise _UnexpectedAnswer(text) from None
        dev.pop("backup_failed", None)
        log.info("%s: settings backed up (%s, %d bytes) by %s", name, reason, entry["size"], user)
        if log_entry:
            self.events.add(
                "backup", event="stored", device=name, reason=reason, note=note, size=entry["size"],
                parts=entry["parts"], user=user,
            )  # fmt: skip
        self._prune(entry, name, spare)
        self.save()
        return entry

    def _prune(self, entry: dict[str, Any], name: object, spare: str | None) -> None:
        """The retention after a new backup of a device (one counter for app and device
        backups); the stored keys of removed device backups go with them. The new backup
        itself is never removed, also when it is not the newest by its time (a clock that
        went back, an imported backup dated ahead), and neither is the one with the ID spare."""
        spared = {entry["id"], spare} if spare else {entry["id"]}
        removed = self.backups.prune(entry["mac"], self.backup_keep, spared)
        for old in removed:
            log.info("%s: oldest backup removed (more than %d stored)", name, self.backup_keep)
            self.events.add(
                "backup", event="pruned", device=name, backup_at=old["at"], keep=self.backup_keep, user=APP_USER
            )
        self._forget_keys(*(old["id"] for old in removed))

    def _forget_keys(self, *backup_ids: str) -> None:
        """Remove the stored keys of these backups; a write error is logged (the key of a
        backup that is gone opens nothing)."""
        try:
            self.backup_keys.remove(*backup_ids)
        except ShellyError as err:
            log.error("Keys of removed device backups not deleted: %s", err)

    # --------------------------------------------------------------------------- Device backups (native)

    @property
    def keys_stored(self) -> bool:
        """Option "Store keys of device backups" (read when used: it applies without a restart)."""
        return self.options.get("backup_keys_store") is True

    @property
    def native_parallel(self) -> int:
        """Option "Devices backed up at the same time (device backups)", 1–5."""
        value = self.options.get("backup_native_parallel")
        return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 5 else 1

    @staticmethod
    def native_support(dev: Device) -> bool | None:
        """Whether a device backup is possible (for the lists): True only if the device
        listed Sys.CreateBackup at its last check with the firmware it runs now; False if
        it cannot have one (Gen1, battery device, older firmware) or did not list it; None
        while unknown (not checked with this firmware yet)."""
        if not dev.get("gen"):
            return None
        if not shelly_backup.native_capable(dev.get("gen"), dev.get("version"), dev.get("battery")):
            return False
        known = dev.get("native_backup")
        if isinstance(known, dict) and known.get("version") == dev.get("version") and isinstance(known.get("ok"), bool):
            return bool(known["ok"])
        return None

    async def detect_native(self, device_id: str, dev: Device) -> None:
        """At a check: ask a device that may have a device backup whether it lists
        Sys.CreateBackup and Sys.CreateDefaultConfig – once per firmware version (kept as
        native_backup and default_config {"version", "ok"}), and again after the device
        refused one of them as unknown (_note_unsupported); a device with default
        configurations then reports their status (read at every check, see
        _read_default_config). A failed request leaves it unknown and never fails the check;
        a sign-in block and a certificate that needs a review are raised (no further request
        to the device)."""
        version = dev.get("version")
        if not shelly_backup.native_capable(dev.get("gen"), version, dev.get("battery")):
            dev.pop("native_backup", None)
            dev.pop("default_config", None)
            return
        records = (dev.get("native_backup"), dev.get("default_config"))
        refused = any(isinstance(r, dict) and r.get("recheck") is True for r in records)
        if refused or self.native_support(dev) is None or self.default_config_support(dev) is None:
            try:
                methods = await shelly_backup.listed_methods(self._target(device_id, dev))
            except (AuthBlockedError, *CERTIFICATE_ERRORS):
                raise
            except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, ValueError) as err:
                log.info("%s: support of device backups unknown: %s", dev.get("name"), error_text(err, 200))
                return
            dev["native_backup"] = {"version": version, "ok": shelly_backup.NATIVE_METHOD in methods}
            found = dev.get("default_config")
            known: dict[str, Any] = found if isinstance(found, dict) else {}
            dev["default_config"] = {**known, "version": version, "ok": shelly_backup.DEFAULT_CONFIG_METHOD in methods}
            dev["default_config"].pop("recheck", None)
        if self.default_config_support(dev):
            await self._read_default_config(device_id, dev)
        else:
            dev.get("default_config", {}).pop("status", None)

    @staticmethod
    def _note_unsupported(dev: Device, field: str) -> None:
        """The device refused a method as unknown (shelly_backup.MethodGoneError): note in its
        record (field "native_backup" or "default_config") that it does not support the
        function, without the last status; the caller saves. The version is the one of the
        last check, although the device usually runs another one by now. "recheck": the next
        check asks the device for its methods even if that version is unchanged
        (detect_native), so a passing refusal does not stay."""
        dev[field] = {"version": dev.get("version"), "ok": False, "recheck": True}

    async def _native_backup(
        self,
        device_id: str,
        dev: Device,
        reason: str,
        note: str | None,
        user: str,
        log_entry: bool,
        step: Callable[[str], None],
        keys_required: bool = False,
    ) -> tuple[dict[str, Any], str | None]:
        """Make a device backup (see shelly_backup.native_create) and store it as a backup
        of the kind "native"; the device counts as restarting meanwhile. With the option
        "Store keys of device backups" the key is stored (if that fails the backup is
        discarded: it could never be restored) and None is returned, else the key itself –
        kept in memory until the result dialog confirms it as saved, never stored or logged.
        Failures are noted and logged like those of an app backup (see _backup) and raised;
        then the retention applies. A device that does not know the method is noted as
        unable to make one (_note_unsupported). keys_required
        (schedule): a backup whose key can no longer be stored (option switched off while the
        device worked) is not stored, its key is never returned. The caller
        checks _native_guard just before, with no await in between."""
        name = dev.get("name")
        ended = asyncio.Event()
        try:
            self.restarting[device_id] = ended  # nothing else reaches the device until its backup is read
            try:
                info, mac = await self._identity(device_id, dev)
                target = shelly_backup.Target(
                    self.session, int(info["gen"]), dev["origin"], self._auth(device_id, dev)
                )
                archive, key = await shelly_backup.native_create(target, step)
            finally:
                if self.restarting.get(device_id) is ended:
                    del self.restarting[device_id]
                ended.set()
            if keys_required and not self.keys_stored:
                raise ShellyError(NO_KEYS_TEXT)  # the key would be lost: the backup could never be restored
            step(STEP_STORE)
            meta = {
                "id": secrets.token_hex(8), "at": int(time.time()), "reason": reason, "note": note,
                "kind": backup_store.KIND_NATIVE, "mac": mac, "gen": int(info["gen"]), "device": name,
                "model": info.get("model"), "type": info.get("type"), "fw": info.get("version"),
                "parts": {"settings": True}, "digest": backup_store.native_digest(archive),
            }  # fmt: skip
            entry = self.backups.add(meta, backup_store.native_data(archive))
            shown: str | None = key
            if self.keys_stored:
                try:
                    self.backup_keys.store(entry["id"], key)
                except ShellyError:
                    self.backups.delete(entry["id"])
                    raise ShellyError(KEY_NOT_STORED) from None
                shown = None
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)  # a certificate that needs a review: keep the presented one
            if isinstance(err, shelly_backup.MethodGoneError):
                self._note_unsupported(dev, "native_backup")  # saved by _backup_failed
            severity = _failure_severity(err, dev)
            self._backup_failed(dev, reason, note, user, err, _failure_text(err), severity, log_entry)
            raise
        except Exception as err:
            log.exception("%s: unexpected error while making a device backup", name)
            text = unexpected_text(err)
            self._backup_failed(dev, reason, note, user, err, text, "error", log_entry)
            raise _UnexpectedAnswer(text) from None
        dev.pop("backup_failed", None)
        dev["native_backup"] = {"version": info.get("version"), "ok": True}
        log.info("%s: device backup stored (%s, %d bytes) by %s", name, reason, entry["size"], user)
        if log_entry:
            self.events.add(
                "backup", event="stored", device=name, reason=reason, note=note, size=entry["size"],
                type=backup_store.KIND_NATIVE, user=user,
            )  # fmt: skip
        self._prune(entry, name, None)
        self.save()
        return entry, shown

    def _backup_failed(
        self,
        dev: Device,
        reason: str,
        note: str | None,
        user: str,
        err: BaseException,
        text: str,
        severity: str,
        log_entry: bool,
    ) -> None:
        """Note a failed backup on the device and in the log. Before an installation
        it is always an error: the installation does not start. A sign-in block is no
        password problem: it is noted as failed, so "Back up now" stays usable."""
        if isinstance(err, AuthBlockedError):
            code = NONE_FAILED
        elif isinstance(err, AuthError):
            code = NONE_PASSWORD
        elif unreachable(err):
            code = NONE_ASLEEP if dev.get("battery") is True else NONE_UNREACHABLE
        else:
            code = NONE_FAILED
        dev["backup_failed"] = {"at": int(time.time()), "reason": code, "message": clip(text, 300)}
        log.warning("%s: backup of the settings failed: %s", dev.get("name"), text)
        if log_entry:
            before_install = reason in ("update", "downgrade")
            self.events.add(
                "backup", severity="error" if before_install else severity, event="failed", device=dev.get("name"),
                reason=reason, note=note, error=clip(text, 300), user=user,
            )  # fmt: skip
        self.save()

    async def backup_now(self, device_id: str, user: str = "unknown") -> dict[str, Any]:
        """"Back up now" for one device. Returns the view of the new backup; raises
        ShellyError if the device cannot be backed up now or does not answer."""
        dev = self._backup_device(device_id)
        try:
            entry = await self._backup(device_id, dev, "manual", user=user)
        except (TimeoutError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            raise ShellyError(_failure_text(err)) from None
        return self._entry_view(entry or {})

    async def backup_before_installation(self, device_id: str, dev: Device, user: str) -> None:
        """The backup right before an update or downgrade is installed (option
        backup_before_install); its ID is kept for the comparison after the update
        (_before_backups). ShellyError if it fails: nothing is installed then (a
        certificate that needs a review keeps its own error and text)."""
        self._before_backups.pop(device_id, None)
        if not self.backup_before_install:
            return
        dev["message"] = "Backing up the settings before the installation"
        reason = "downgrade" if dev.get("downgrade") else "update"
        try:
            entry = await self._backup(
                device_id, dev, reason, f"{dev.get('version')} → {dev.get('pending_version')}", user
            )
            if entry is not None and reason == "update":
                self._before_backups[device_id] = entry["id"]
        except CERTIFICATE_ERRORS:
            raise  # the certificate needs a review: its own error and text (nothing was sent)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            raise ShellyError(
                f"Backup before the installation failed – nothing was installed: {_failure_text(err)}"
            ) from None

    async def compare_after_update(self, device_id: str, backup_id: str, user: str) -> None:
        """Comparison after a confirmed update: the device is read again (after
        AFTER_UPDATE_WAIT_S, so its scripts have started) and compared with the backup
        made right before the installation (shelly_backup.after_update). The result is
        kept on the device as after_update ({"at", "backup_at", "from_version",
        "to_version", ...}, or {"at", "error"}) until the next check of the device (the
        check after an intermediate version keeps it) or its next installation, and
        logged with the names of the changed settings (no values) and the stopped
        scripts. Fields the new firmware removed ("gone") are kept and counted, but are
        no changes and raise no warning. Nothing is changed on the device. Never raises:
        an unexpected error is logged and kept as the error of the comparison, so the
        caller goes on."""
        await asyncio.sleep(AFTER_UPDATE_WAIT_S)
        dev = self.devices.get(device_id)
        if dev is None or not self._comparison_current(device_id, dev):
            return
        try:
            await self._compare(device_id, dev, backup_id, user)
        except Exception as err:
            # An answer of an unexpected shape: the update stays confirmed, only the comparison is missing
            log.exception("%s: unexpected error in the comparison after the update", dev.get("name"))
            if self._comparison_current(device_id, dev):
                self._comparison_failed(dev, unexpected_text(err), user)

    def _comparison_current(self, device_id: str, dev: Device) -> bool:
        """The comparison still belongs to the update that started it: the device is
        known as this entry, still marked "Updated" and not installing again (a new
        installation started during the wait or the read would get an old result)."""
        return self.devices.get(device_id) is dev and bool(dev.get("updated")) and device_id not in self.installing

    def _comparison_failed(self, dev: Device, text: str, user: str) -> None:
        """Keep and log a failed comparison after an update."""
        log.warning("%s: comparison after the update failed: %s", dev.get("name"), text)
        dev["after_update"] = {"at": int(time.time()), "error": clip(text, 300)}
        self.events.add(
            "backup", severity="warning", event="compared", device=dev.get("name"), error=clip(text, 300), user=user
        )
        self.save()

    async def _compare(self, device_id: str, dev: Device, backup_id: str, user: str) -> None:
        """Read the device, compare it with the backup and keep the result (see
        compare_after_update); nothing is written if the device started another
        installation meanwhile."""
        name = dev.get("name")
        try:
            entry = self._stored(backup_id)
            _meta, before = self.backups.load(backup_id)
            _meta_now, now = await self._read_backup(device_id, dev)
        except (TimeoutError, ShellyError, BackupError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            if self._comparison_current(device_id, dev):
                self._comparison_failed(dev, _failure_text(err), user)
            return
        if not self._comparison_current(device_id, dev):
            return
        result = shelly_backup.after_update(int(entry["gen"]), before, now)
        dev["after_update"] = {
            "at": int(time.time()), "backup_at": entry["at"],
            "from_version": entry.get("fw"), "to_version": dev.get("version"), **result,
        }  # fmt: skip
        scripts = result["scripts"]
        # Fields the new firmware removed ("gone") are no findings: only changes and stopped scripts warn
        severity = "warning" if result["changed_count"] or scripts["stopped"] else "success"
        # The log entry keeps the names of the first changed settings, never their values
        # (they may hold e.g. a server address with a token); the dialog of the device shows the values
        changed_keys = [row["key"] for row in result["changed"][:LOG_CHANGED_ROWS]]
        self.events.add(
            "backup", severity=severity, event="compared", device=name, changed=result["changed_count"],
            new_fields=result["new_count"], gone_fields=result["gone_count"], scripts_before=scripts["before"],
            scripts_stopped=scripts["stopped"], changed_keys=changed_keys or None, user=user,
        )  # fmt: skip
        log.info(
            "%s: compared after the update: %d changed, %d new, %d removed",
            name, result["changed_count"], result["new_count"], result["gone_count"],
        )  # fmt: skip
        self.save()

    def after_update_seen(self, device_id: str) -> bool:
        """"Seen" in the comparison after an update: the line below the firmware of the
        device goes away, the comparison stays in its row menu. False without one."""
        comparison = self.devices[device_id].get("after_update")
        if not isinstance(comparison, dict):
            return False
        comparison["seen"] = True
        self.save()
        return True

    @contextlib.asynccontextmanager
    async def _run_limit(self, dev: Device, reason: str, note: str | None, user: str) -> AsyncIterator[None]:
        """The time limit of one device of a run (DEVICE_RUN_S): a device that has not
        finished by then is stopped, noted as failed (DEVICE_RUN_SLOW) and raised as
        ShellyError, so it ends "not stored" while the other devices go on. Any other
        TimeoutError (a request to the device) is raised unchanged."""
        limit = asyncio.timeout(DEVICE_RUN_S)
        try:
            async with limit:
                yield
        except TimeoutError:
            if not limit.expired():
                raise
            err = _TooSlow(DEVICE_RUN_SLOW)
            self._backup_failed(dev, reason, note, user, err, DEVICE_RUN_SLOW, "error", False)
            raise err from None

    async def _backup_result(
        self,
        device_id: str,
        reason: str,
        note: str | None,
        user: str,
        only_changed: bool = False,
        log_entry: bool = True,
    ) -> dict[str, Any]:
        """The backup of one device of a run ("Back up now" for several devices,
        schedule), which never fails as a whole: {"id", "device", "result", "severity",
        "detail", "size", "parts", "last"} with result RESULT_*; severity is the one
        of the device in the log entry of the run, detail the error of a backup that
        was not stored, last the time of the newest backup the device keeps."""
        dev = self.devices.get(device_id) or {}
        result: dict[str, Any] = {"id": device_id, "device": str(dev.get("name") or "?"), "severity": "success"}
        try:
            self._run_guard(device_id, dev)
            async with self._run_limit(dev, reason, note, user):
                entry = await self._backup(device_id, dev, reason, note, user, only_changed, log_entry)
            if entry is None:
                result["result"] = RESULT_UNCHANGED
            else:
                result.update(result=RESULT_STORED, size=entry["size"], parts=entry["parts"])
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            self._failed_result(result, err, dev)
        return result

    def _run_guard(self, device_id: str, dev: Device) -> None:
        """Refuse a device of a run that cannot be backed up now (ShellyError)."""
        if device_id in self.installing or dev.get("status") == STATUS_INSTALLING:
            raise ShellyError("Installation in progress")
        if device_id in self.restoring:
            raise ShellyError("A backup is being restored")
        if device_id in self.restarting:
            raise ShellyError("The Shelly is restarting")
        if dev.get("removed"):
            raise ShellyError(REMOVED_TEXT)
        if not dev.get("origin") or not dev.get("gen"):
            raise _NotChecked("Device has not been checked successfully yet")

    def _native_guard(self, device_id: str, dev: Device) -> None:
        """Refuse a device whose device backup (it restarts the device) cannot start now
        (ShellyError): _run_guard, any other work on it (device_busy: a check, Reload Device
        Info, a restart from the app) or a password action."""
        self._run_guard(device_id, dev)
        busy = self.device_busy(device_id)
        if busy:
            raise ShellyError(BLOCKER_TEXTS[busy])
        if device_id in self.password_actions:
            raise ShellyError(PASSWORD_RUNNING)

    def _failed_result(self, result: dict[str, Any], err: BaseException, dev: Device) -> None:
        """Fill the result of a device of a run whose backup was not stored."""
        if unreachable(err):
            result["result"] = RESULT_ASLEEP if dev.get("battery") is True else RESULT_UNREACHABLE
        else:
            result["result"] = RESULT_REFUSED
        result.update(severity=_failure_severity(err, dev), detail=_failure_text(err))
        newest = next(iter(self.backups.of(dev.get("mac"))), None)
        if newest is not None:
            result["last"] = newest["at"]

    async def _native_result(
        self,
        device_id: str,
        reason: str,
        note: str | None,
        user: str,
        slots: asyncio.Semaphore,
        native_slots: asyncio.Semaphore,
        step: Callable[[str], None] | None = None,
        keys_required: bool = False,
        fallback_to: Callable[[str], None] | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """A device backup of one device of a run ("Back up now", schedule), which never
        fails as a whole: (result as _backup_result plus "kind", the key that the run keeps until
        its result dialog confirms it as saved, or None).
        Whether the device can do one is asked anew (one of BACKUP_PARALLEL reads at a time);
        a device that cannot, or that no longer knows the method at its turn
        (shelly_backup.MethodGoneError: it was not restarted), gets an app backup without a
        restart (result "fallback" with
        FALLBACK_*, severity warning – always stored, never skipped as unchanged); fallback_to
        is called with that FALLBACK_* before its app backup starts, and step is then never
        called for the device (no step of a device backup is shown for it). The device
        backups themselves wait for one of native_slots; once the device has one, it is
        checked again (_native_guard: refused while other work runs on it, never restarted
        under it). keys_required (schedule): refused without a restart once the keys are no
        longer stored (option switched off during the run). No log entry per device."""
        dev = self.devices.get(device_id) or {}
        result: dict[str, Any] = {"id": device_id, "device": str(dev.get("name") or "?"), "severity": "success"}
        key: str | None = None
        try:
            self._run_guard(device_id, dev)
            fallback = FALLBACK_GEN1 if dev.get("gen") == 1 else None
            if dev.get("battery") is True:
                fallback = fallback or FALLBACK_BATTERY
            if fallback is None:
                async with slots:
                    supported = await self._native_now(device_id, dev)
                fallback = None if supported else FALLBACK_UNSUPPORTED
            if fallback is None:
                try:
                    async with native_slots:
                        self._native_guard(device_id, dev)  # again, right before the restart: it may have waited long
                        if keys_required and not self.keys_stored:
                            raise ShellyError(NO_KEYS_TEXT)
                        async with self._run_limit(dev, reason, note, user):
                            native, key = await self._native_backup(
                                device_id, dev, reason, note, user, False, step or (lambda _name: None), keys_required
                            )
                    result.update(result=RESULT_STORED, kind=backup_store.KIND_NATIVE, size=native["size"])
                    return result, key
                except shelly_backup.MethodGoneError:
                    fallback = FALLBACK_UNSUPPORTED  # nothing was changed on the device, no restart
            if fallback_to is not None:
                fallback_to(fallback)
            async with slots, self._run_limit(dev, reason, note, user):
                self._run_guard(device_id, dev)  # again: the device may have waited for its turn
                entry = await self._backup(device_id, dev, reason, note, user, log_entry=False)
            result.update(
                result=RESULT_STORED, kind=backup_store.KIND_APP, fallback=fallback, severity="warning",
                size=(entry or {}).get("size"), parts=(entry or {}).get("parts"),
            )  # fmt: skip
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            self._failed_result(result, err, dev)
        return result, key

    async def _native_now(self, device_id: str, dev: Device) -> bool:
        """Whether the device can do a device backup, asked now (sure detection: its
        firmware and Sys.CreateBackup in its list of methods); kept for the lists. A
        certificate that needs a review is raised (no backup of the device, no fallback), and
        so is another Shelly at its address (see _identity: refused at its /shelly answer,
        before the signed list of methods is asked for)."""
        if not shelly_backup.native_capable(dev.get("gen"), dev.get("version"), dev.get("battery")):
            return False
        try:
            await self._identity(device_id, dev)
            ok = await shelly_backup.native_supported(self._target(device_id, dev))
        except CERTIFICATE_ERRORS as err:
            await self._note_certificate(dev, err)  # nothing was sent; the presented certificate is kept
            raise
        dev["native_backup"] = {"version": dev.get("version"), "ok": ok}
        return ok

    def backup_run_blocker(self) -> str | None:
        """Why a run for several devices cannot start now (BLOCK_* code), else None – the rule of
        the buttons "Back up now" and "Set default config" of the Backups tab (state field
        backup_blocker) and of reserve_backup_run: an unfinished backup run, the full check, a
        schedule run, a restore."""
        if self.backup_job is not None and not self.backup_job["finished"]:
            return BLOCK_BACKUP_RUN
        if self.checking:
            return BLOCK_SCANNING
        if self.schedule_running is not None:
            return BLOCK_SCHEDULE
        if self.restoring:
            return BLOCK_RESTORING
        return None

    def reserve_backup_run(
        self,
        devices: object,
        kind: object = backup_store.KIND_APP,
        *,
        password: object = None,
        acknowledged: object = None,
    ) -> list[str]:
        """"Back up now" for several devices (or one device backup): reserve the run
        synchronously, before its background task starts. devices: "all" (every listed
        Shelly that is not removed) or a list of device IDs; kind: "app", "native"
        (device backups, see _native_result) or "default_config" (KIND_DEFAULT_CONFIG, see
        _run_default_configs). Returns the IDs; ValueError for an invalid selection,
        ShellyError while something runs that changes devices.

        A run of default configurations needs more, checked in this order: the option
        "Manage default configurations" (ShellyError DEFAULT_CONFIG_OFF), a list of device
        IDs ("all" is refused), the tick acknowledged (True: "the devices restart now and a
        factory reset no longer empties them"), a password while a chosen device has no
        default configuration (exists False) – a given password follows the rule of the
        device passwords (credentials.validate_password). The password stays in memory
        (_run_password) until the run ends."""
        if not isinstance(kind, str) or kind not in RUN_TYPES:
            raise ValueError(TYPE_EXPECTED)
        default_run = kind == KIND_DEFAULT_CONFIG
        if default_run and not self.default_config_managed:
            raise ShellyError(DEFAULT_CONFIG_OFF)
        code = self.backup_run_blocker()
        if code:
            raise ShellyError(self.block_text(code))
        if self._run_keys:
            raise ShellyError(KEYS_WAITING)
        if devices == "all" and not default_run:
            ids = [i for i, d in self.devices.items() if not d.get("removed")]
        elif (
            isinstance(devices, list)
            and 0 < len(devices) <= timetable.MAX_DEVICES
            and all(isinstance(i, str) and i in self.devices for i in devices)
            and len(set(devices)) == len(devices)
        ):
            ids = list(devices)
        else:
            raise ValueError(DEVICE_IDS_EXPECTED if default_run else 'devices: "all" or a list of device IDs expected')
        if not ids:
            raise ShellyError("No device to back up")
        secret: str | None = None
        if default_run:
            if acknowledged is not True:
                raise ValueError(DEFAULT_NOT_ACKNOWLEDGED)
            new = any(self.default_config_view(i, self.devices[i])["exists"] is False for i in ids)
            if new and password is None:
                raise ValueError(DEFAULT_PASSWORD_MISSING)
            if password is not None:
                secret = validate_password(password)
        # steps: device ID -> running step of its device backup (progress of the dialog);
        # fallbacks: device ID -> FALLBACK_* of a device that gets an app backup instead (it has
        # no steps); keys: number of keys waiting until the result dialog confirms them as saved
        # (take_run_keys, clear_backup_run), never the keys
        self.backup_job = {
            "total": len(ids), "done": 0, "finished": False, "results": [], "kind": kind, "steps": {}, "fallbacks": {},
            "keys": 0,
            "keys_stored": kind == backup_store.KIND_NATIVE and self.keys_stored,
            "device": self.devices[ids[0]].get("name") if len(ids) == 1 else None,  # name of a run of one device
        }  # fmt: skip
        if default_run:
            # devices: the chosen ones in their order; password_stored: the typed password is
            # stored encrypted once a device took it (False again if that did not happen)
            self.backup_job.update(
                devices=[{"id": i, "name": self.devices[i].get("name")} for i in ids],
                password_stored=secret is not None and self.default_config_passwords_kept,
            )
            self._run_password = secret
        self._run_keys = []
        return ids

    async def run_backups(self, ids: list[str], user: str = "unknown") -> None:
        """Back up the devices of a reserved run, BACKUP_PARALLEL at a time; the
        result per device is collected in backup_job for the dialog. The run writes
        one log entry that names every device – also when the app stops during it. A run of
        default configurations goes its own way (_run_default_configs)."""
        job = self.backup_job
        if job is None:
            return
        if job["kind"] == KIND_DEFAULT_CONFIG:
            await self._run_default_configs(job, ids, user)
            return
        slots = asyncio.Semaphore(BACKUP_PARALLEL)
        native_slots = asyncio.Semaphore(self.native_parallel)
        started = time.monotonic()
        interrupted = False

        async def one(device_id: str) -> None:
            """One device of the run."""
            if job["kind"] == backup_store.KIND_NATIVE:

                def step(name: str) -> None:
                    """Progress of the device backup of this device."""
                    if device_id not in job["fallbacks"]:
                        job["steps"][device_id] = name

                def fallback_to(reason: str) -> None:
                    """This device gets an app backup instead: no steps of a device backup for it."""
                    job["fallbacks"][device_id] = reason
                    job["steps"].pop(device_id, None)

                result, key = await self._native_result(
                    device_id, "manual", None, user, slots, native_slots, step, fallback_to=fallback_to
                )
                job["steps"].pop(device_id, None)
                if key is not None:
                    self._run_keys.append({"id": device_id, "device": result["device"], "key": key})
                    job["keys"] = len(self._run_keys)
            else:
                async with slots:
                    result = await self._backup_result(device_id, "manual", None, user, log_entry=False)
            job["results"].append(result)
            job["done"] += 1

        try:
            await asyncio.gather(*(one(device_id) for device_id in ids))
        except asyncio.CancelledError:
            interrupted = True
            raise
        finally:
            job["finished"] = True
            self._log_backup_run(job["results"], len(ids), user, time.monotonic() - started, interrupted, job["kind"])

    def _log_backup_run(
        self,
        results: list[dict[str, Any]],
        chosen: int,
        user: str,
        duration: float,
        interrupted: bool,
        kind: str = backup_store.KIND_APP,
    ) -> None:
        """The log entry of a run of "Back up now" over several devices: the counts
        and one finding per device ({"device", "result", "severity", "detail", "size",
        "parts", "kind", "fallback"}), sorted by name. Its severity is the highest of its
        devices; a run the app stopped is at least a warning. A run of device backups
        counts the device backups and the app backups made instead."""
        stored = sum(1 for r in results if r["result"] == RESULT_STORED)
        asleep = sum(1 for r in results if r["result"] == RESULT_ASLEEP)
        failed = len(results) - stored - asleep
        parts = [f"{stored} stored"]
        if kind == backup_store.KIND_NATIVE:
            native = sum(1 for r in results if r.get("kind") == backup_store.KIND_NATIVE)
            parts[0] += f" ({native} device backups, {stored - native} app backups)"
        if asleep:
            parts.append(f"{asleep} asleep")
        if failed:
            parts.append(f"{failed} not backed up")
        if interrupted:
            parts.append("interrupted – the app stopped")
        text = " · ".join(parts)
        fields = ("device", "result", "severity", "detail", "size", "parts", "kind", "fallback")
        findings = [{f: r[f] for f in fields if r.get(f) is not None} for r in results]
        findings.sort(key=lambda f: str(f["device"]).casefold())
        self.events.add(
            "backup",
            severity=worst("warning" if interrupted else "success", *(str(r["severity"]) for r in results)),
            event="run",
            type=kind if kind == backup_store.KIND_NATIVE else None,
            devices=chosen,
            stored=stored,
            duration=round(duration),
            result=text,
            findings=findings or None,
            interrupted=True if interrupted else None,
            user=user,
        )
        log.info("Backup run of %d device(s) by %s: %s", chosen, user, text)

    def clear_backup_run(self, keys_saved: object = False) -> None:
        """The dialog showed the result of the finished run: forget it. While keys of its
        device backups wait (take_run_keys), only the result dialog forgets them, with the
        tick "I have saved the key(s)" (keys_saved True); without it the run and its keys
        stay (ShellyError KEYS_WAITING), so no other way loses them."""
        if self.backup_job is None or not self.backup_job["finished"]:
            return
        if self._run_keys and keys_saved is not True:
            raise ShellyError(KEYS_WAITING)
        self.backup_job = None
        self._run_keys = []
        self._run_password = None

    def take_run_keys(self) -> list[dict[str, str]]:
        """The keys of the device backups of the finished run whose keys are not stored:
        [{"id", "device", "key"}]. They stay in memory only – never on disk, in the state or
        the log, gone with a restart of the app – and can be fetched again (a failed request,
        a reload of the page) until the result dialog confirms them as saved (clear_backup_run).
        Without a run (confirmed already, e.g. in another tab, or the app restarted):
        NO_KEYS_WAITING."""
        job = self.backup_job
        if job is None:
            raise ShellyError(NO_KEYS_WAITING)  # e.g. confirmed in another browser tab meanwhile
        if not job["finished"]:
            raise ShellyError("The backup run has not finished yet")
        return list(self._run_keys)

    # --------------------------------------------------------------------------------------------- Views

    def _entry_view(self, entry: dict[str, Any]) -> dict[str, Any]:
        """One backup for the UI (no digest, no MAC address); key: a device backup whose
        key is stored (only while the option is on: "Show key"), never the key."""
        view = {key: entry.get(key) for key in ENTRY_VIEW}
        view["key"] = self.keys_stored and entry.get("kind") == backup_store.KIND_NATIVE and self.backup_keys.has(
            str(entry.get("id"))
        )
        return view

    def _device_by_mac(self, mac: object) -> tuple[str, Device] | None:
        """The listed device with this MAC address."""
        wanted = normalize_mac(mac)
        if wanted is None:
            return None
        return next(((i, d) for i, d in self.devices.items() if normalize_mac(d.get("mac")) == wanted), None)

    def _no_backup(self, device_id: str, dev: Device) -> dict[str, Any]:
        """Why a device has no backup: {"reason"} (NONE_*, None: none was made yet)
        plus the time and message of a failed attempt."""
        if dev.get("removed"):
            return {"reason": NONE_REMOVED}
        if dev.get("auth_enabled") is True and not self.credentials.has_device_password(device_id):
            return {"reason": NONE_PASSWORD}
        failed = dev.get("backup_failed")
        if isinstance(failed, dict):
            return {"reason": failed.get("reason"), "at": failed.get("at"), "message": failed.get("message")}
        return {"reason": None}

    def backup_counts(self) -> dict[str, dict[str, Any]]:
        """Per MAC address: {"count", "kept", "last", "reason", "size"} of its stored
        backups (last, reason: time and reason of the newest one)."""
        counts: dict[str, dict[str, Any]] = {}
        for entry in self.backups.entries:  # newest first
            row = counts.setdefault(
                entry["mac"], {"count": 0, "kept": 0, "last": entry["at"], "reason": entry["reason"], "size": 0}
            )
            row["count"] += 1
            row["kept"] += 1 if entry["kept"] else 0
            row["size"] += entry["size"]
        return counts

    def backups_view(self) -> dict[str, Any]:
        """Everything the Backups tab and the "Backups" dialog of a device show: every
        listed device with its backups (newest first) or the reason why it has none,
        then the backups of devices that are no longer listed (id None)."""
        by_mac: dict[str, list[dict[str, Any]]] = {}
        for entry in self.backups.entries:
            by_mac.setdefault(entry["mac"], []).append(self._entry_view(entry))
        devices: list[dict[str, Any]] = []
        for device_id, dev in self.devices.items():
            listed = by_mac.pop(normalize_mac(dev.get("mac")) or "", [])
            devices.append(
                {
                    "id": device_id,
                    "name": dev.get("name"),
                    "shelly_name": dev.get("shelly_name"),
                    "model": dev.get("model"),
                    "gen": dev.get("gen"),
                    "version": dev.get("version"),
                    "removed": bool(dev.get("removed")),
                    "battery": dev.get("battery") is True,
                    "ignored": bool(dev.get("ignored")),
                    "native": self.native_support(dev),
                    "backups": listed,
                    "none": None if listed else self._no_backup(device_id, dev),
                }
            )
        for mac, listed in by_mac.items():
            newest = self.backups.get(listed[0]["id"]) or {}
            devices.append(
                {
                    "id": None,
                    "mac": mac,
                    "name": newest.get("device") or mac,
                    "model": newest.get("model"),
                    "gen": newest.get("gen"),
                    "backups": listed,
                    "none": None,
                }
            )
        return {
            "rev": self.backups.rev,
            "keep": self.backup_keep,
            "keys_stored": self.keys_stored,
            "totals": self.backups.totals(),
            "warning": self.backups.warning,
            "devices": devices,
        }

    # ------------------------------------------------------------------------------- Keeping and deleting

    def _stored(self, backup_id: object) -> dict[str, Any]:
        """Index entry of a stored backup; KeyError for an unknown ID."""
        entry = self.backups.get(backup_id) if isinstance(backup_id, str) else None
        if entry is None:
            raise KeyError(backup_id)
        return entry

    def _in_restore(self, backup_id: str) -> bool:
        """True while exactly this backup is being restored."""
        job = self.restore_job
        return job is not None and not job["finished"] and job["backup"] == backup_id

    def keep_backup(self, backup_id: str, kept: object) -> dict[str, Any]:
        """Mark a backup as kept (never removed automatically, not counted by the
        retention) or take the mark off; without the mark the retention applies again
        at the next backup of the device."""
        self._stored(backup_id)
        if not isinstance(kept, bool):
            raise ValueError("kept: true or false expected")
        return self._entry_view(self.backups.set_kept(backup_id, kept))

    def delete_backup(self, backup_id: str, confirm: object, user: str = "unknown") -> None:
        """Delete one backup (only with confirm). Logged."""
        entry = self._stored(backup_id)
        if confirm is not True:
            raise ValueError("Deletion not confirmed")
        if self._in_restore(backup_id):
            raise ShellyError("This backup is being restored – please try again afterwards")
        self.backups.delete(backup_id)
        self._forget_keys(backup_id)
        known = self._device_by_mac(entry["mac"])
        name = known[1].get("name") if known else entry.get("device")
        log.info("%s: backup of %s deleted by %s", name, timetable.local_text(entry["at"], self.tz), user)
        self.events.add(
            "backup", event="deleted", device=name, backup_at=entry["at"], reason=entry["reason"], user=user
        )

    def show_backup_key(self, backup_id: str, user: str = "unknown") -> str:
        """"Show key" of a device backup while the keys are stored: the key itself, the one
        answer that carries it (the log names the request, never the key)."""
        entry = self._stored(backup_id)
        key = self.backup_keys.get(backup_id) if self.keys_stored else None
        if entry.get("kind") != backup_store.KIND_NATIVE or key is None:
            raise ShellyError("No key is stored for this backup")
        known = self._device_by_mac(entry["mac"])
        name = known[1].get("name") if known else entry.get("device")
        when = timetable.local_text(entry["at"], self.tz)
        log.info("%s: key of the device backup of %s shown to %s", name, when, user)
        self.events.add("backup", event="key_shown", device=name, backup_at=entry["at"], user=user)
        return key

    def stored_backup_keys(self, user: str = "unknown") -> list[dict[str, Any]]:
        """The stored keys of every device backup in the store (backup export dialog, "Show
        stored keys"): [{"id", "device", "at", "key"}] by device name, newest first – device: the
        listed device's name, else the name of the backup. Empty while keys are not stored
        (the key file is not read then); a key that cannot be opened is left out. The answer
        is the one that carries them (the log names the request and the count, never a key)."""
        if not self.keys_stored:
            return []
        keys: list[dict[str, Any]] = []
        for entry in self.backups.entries:
            if entry.get("kind") != backup_store.KIND_NATIVE or not self.backup_keys.has(str(entry.get("id"))):
                continue
            key = self.backup_keys.get(str(entry["id"]))
            if key is None:
                continue
            known = self._device_by_mac(entry["mac"])
            name = str((known[1].get("name") if known else None) or entry.get("device") or entry["mac"])
            keys.append({"id": entry["id"], "device": name, "at": entry["at"], "key": key})
        keys.sort(key=lambda k: (k["device"].casefold(), -k["at"]))
        if keys:
            log.info("%d stored key(s) of device backups shown to %s", len(keys), user)
            self.events.add("backup", event="keys_shown", count=len(keys), device=None, user=user)
        return keys

    def options_saved(self, changed: list[str], user: str) -> None:
        """Switching "Store keys of device backups" off deletes every stored key at once
        (logged with the count); the layers above pause their schedules of device backups.
        Switching "Store passwords of default configurations" or "Manage default
        configurations" off deletes the stored passwords of default configurations."""
        super().options_saved(changed, user)
        if "backup_keys_store" in changed and not self.keys_stored:
            self._drop_keys(user)
        default_options = {"default_config_manage", "default_config_passwords_store"}
        if default_options & set(changed) and not self.default_config_passwords_kept:
            self._drop_default_passwords(user)

    def _drop_keys(self, user: str) -> None:
        """Delete the stored keys while the option is off (also at the start, if the file
        still holds some); a write error is logged."""
        try:
            count = self.backup_keys.clear()
        except ShellyError as err:
            log.error("Stored keys of device backups not deleted: %s", err)
            return
        if count:
            log.info("%d stored key(s) of device backups deleted by %s", count, user)
            self.events.add("backup", event="keys_deleted", count=count, device=None, user=user)

    # ------------------------------------------------------------------------------ Default configuration
    # A copy of the whole setup that the device keeps itself (see shelly_backup): set and
    # replaced with its password while the device restarts (one device at a time, in the
    # background: default_config_job), removed without a restart. Only while the option
    # "Manage default configurations" is on; its status is shown in any case. Log entries
    # have the kind "config" (never the password). The password
    # comes with the request or, while "Store passwords of default configurations" is on,
    # from credentials.DefaultConfigPasswords; it goes to the device only.

    @property
    def default_config_managed(self) -> bool:
        """Option "Manage default configurations" (read when used: it applies without a restart)."""
        return self.options.get("default_config_manage") is True

    @property
    def default_config_passwords_kept(self) -> bool:
        """Passwords of default configurations are stored: both options "Manage default
        configurations" and "Store passwords of default configurations" are on."""
        return self.default_config_managed and self.options.get("default_config_passwords_store") is True

    @staticmethod
    def default_config_support(dev: Device) -> bool | None:
        """Whether the device can keep a default configuration: True only if it listed
        Sys.CreateDefaultConfig at its last check with the firmware it runs now; False if it
        cannot (Gen1, battery device, older firmware) or did not list it; None while unknown."""
        if not dev.get("gen"):
            return None
        if not shelly_backup.native_capable(dev.get("gen"), dev.get("version"), dev.get("battery")):
            return False
        known = dev.get("default_config")
        if isinstance(known, dict) and known.get("version") == dev.get("version") and isinstance(known.get("ok"), bool):
            return bool(known["ok"])
        return None

    async def _read_default_config(self, device_id: str, dev: Device) -> None:
        """Read the status of the default configuration (Sys.GetStatus) into the device
        (default_config.status, with the time it was read). A device that reports none has
        no use for a stored password: it is deleted. A failed request keeps the last status
        and never fails the check; a sign-in block and a certificate that needs a review are
        raised."""
        try:
            view = await shelly_backup.default_config_status(self._target(device_id, dev))
        except (AuthBlockedError, *CERTIFICATE_ERRORS):
            raise
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, ValueError) as err:
            log.info("%s: default configuration not read: %s", dev.get("name"), error_text(err, 200))
            return
        self._keep_default_status(dev, view)
        if view is not None and view.get("exists") is False and self.default_config_passwords.has(device_id):
            self._forget_default_password(device_id)  # removed outside this app: its password is of no use
            log.info("%s: no default configuration on the device – its stored password was deleted", dev.get("name"))

    @staticmethod
    def _keep_default_status(dev: Device, view: dict[str, Any] | None) -> None:
        """Keep the status of the default configuration the device reported (None: none)."""
        known = dev.setdefault("default_config", {"version": dev.get("version"), "ok": True})
        if view is None:
            known.pop("status", None)
        else:
            known["status"] = {**view, "at": int(time.time())}

    def default_config_view(self, device_id: str, dev: Device) -> dict[str, Any]:
        """The default configuration of a device for the UI: {"supported" (True, False,
        None: unknown), "exists" (None: not read), "created", "error", "max_size", "read"
        (time of the last read), "password_stored"} – never the password."""
        known = dev.get("default_config")
        found = known.get("status") if isinstance(known, dict) else None
        status: dict[str, Any] = found if isinstance(found, dict) else {}
        return {
            "supported": self.default_config_support(dev),
            "exists": status.get("exists"),
            "created": status.get("created"),
            "error": status.get("error"),
            "max_size": status.get("max_size"),
            "read": status.get("at"),
            "password_stored": self.default_config_passwords_kept and self.default_config_passwords.has(device_id),
        }

    def default_config_blocker(self, device_id: str, in_run: bool = False) -> str | None:
        """Why the default configuration of the device cannot be set, replaced or removed
        now (BLOCK_* code), else None: work on the device (edit_blocker: installation,
        check, reload, restore, restart – a device backup and setting a default
        configuration count as a restart), a run of "Back up now" (not asked with in_run: the
        run of default configurations that asks is that run), a schedule run, or a
        certificate that needs a review."""
        code = self.edit_blocker(device_id)
        if code:
            return code
        if not in_run and self.backup_job is not None and not self.backup_job["finished"]:
            return BLOCK_BACKUP_RUN
        if self.schedule_running is not None:
            return BLOCK_SCHEDULE
        if needs_review(self.devices.get(device_id, {})):
            return BLOCK_CERTIFICATE
        return None

    def _default_config_device(self, device_id: str) -> Device:
        """Device whose default configuration may be changed now: the option is on, the
        device supports it, it is listed in Home Assistant and nothing blocks it
        (default_config_blocker); ShellyError with the reason otherwise (support not known
        yet: DEFAULT_CONFIG_UNKNOWN, never "cannot")."""
        if not self.default_config_managed:
            raise ShellyError(DEFAULT_CONFIG_OFF)
        dev = self.devices[device_id]
        if dev.get("removed"):
            raise ShellyError(DEFAULT_CONFIG_REMOVED)
        support = self.default_config_support(dev)
        if support is False:
            raise ShellyError(shelly_backup.DEFAULT_CONFIG_UNSUPPORTED)
        if support is None:
            raise ShellyError(DEFAULT_CONFIG_UNKNOWN)
        code = self.default_config_blocker(device_id)
        if code:
            raise ShellyError(self.block_text(code))
        if device_id in self._default_removing:
            raise ShellyError(DEFAULT_CONFIG_BUSY)
        return dev

    def _default_password_for(self, device_id: str, password: object) -> tuple[str, bool]:
        """(password, typed): the one of the request (checked by the rule of the Gen2+ device
        passwords, credentials.validate_password), else the stored one while passwords are
        stored; ValueError if there is none."""
        if password is not None:
            return validate_password(password), True
        stored = self.default_config_passwords.get(device_id) if self.default_config_passwords_kept else None
        if stored is None:
            raise ValueError(DEFAULT_PASSWORD_MISSING)
        return stored, False

    def reserve_default_config(
        self, device_id: str, password: object, acknowledged: object, user: str, client: object = None
    ) -> None:
        """Set the current setup as the default configuration of the device (or replace
        it): check the request and reserve it synchronously (one device at a time; the
        device counts as restarting from now on), run_default_config does the work.
        acknowledged: the tick "the device restarts now and a factory reset no longer
        empties it". client: random ID of the browser that asks (DEFAULT_CONFIG_CLIENT_RE;
        only that browser opens the result by itself; None: none does). ValueError for a
        missing tick or password or a malformed client, ShellyError if it is not possible
        now (also while the status is not known: setting and replacing differ)."""
        if client is not None and not (isinstance(client, str) and DEFAULT_CONFIG_CLIENT_RE.fullmatch(client)):
            raise ValueError("Invalid browser ID")
        dev = self._default_config_device(device_id)
        job = self.default_config_job
        if job is not None and not job["finished"]:
            raise ShellyError(DEFAULT_CONFIG_BUSY)
        if self.default_config_view(device_id, dev)["exists"] is None:
            raise ShellyError(DEFAULT_CONFIG_UNKNOWN)
        if acknowledged is not True:
            raise ValueError(DEFAULT_NOT_ACKNOWLEDGED)
        secret, typed = self._default_password_for(device_id, password)
        status = self.default_config_view(device_id, dev)
        self._default_password = secret
        self._default_typed = typed
        self.restarting[device_id] = asyncio.Event()  # nothing else reaches the device meanwhile
        self.default_config_job = {
            "id": device_id, "device": dev.get("name"), "replace": status["exists"] is True, "user": user,
            "step": None, "finished": False, "ok": None, "error": None, "too_big": None, "back_s": None,
            "created": None, "stored": False, "store_error": None, "client": client,
        }  # fmt: skip

    async def run_default_config(self) -> None:
        """Carry out the reserved default configuration (see shelly_backup.default_config_create):
        identity of the device (another Shelly at its address is refused), request, restart,
        wait for its confirmation. The result is kept in default_config_job for the dialog
        and logged; a password typed in the dialog is stored afterwards while passwords are
        stored. The password is forgotten at the end in any case. A failure from the restart
        on leaves the status unknown: once the device is released, it is checked again
        (_recheck_after_restart)."""
        job, secret = self.default_config_job, self._default_password
        if job is None or secret is None or job["finished"]:
            return
        device_id, user = job["id"], job["user"]
        dev = self.devices.get(device_id)
        ended = self.restarting.get(device_id) or asyncio.Event()

        def step(name: str) -> None:
            """Progress of the dialog."""
            job["step"] = name

        try:
            if dev is None:
                job["error"] = "Device is not known anymore"
                self._default_failed(None, job, "warning")
            else:
                await self._default_config_work(device_id, dev, secret, self._default_typed, job, step)
        finally:
            job["finished"] = True
            self._default_password = None
            if self.restarting.get(device_id) is ended:
                del self.restarting[device_id]
            ended.set()
        if job["ok"] is False and job["step"] == shelly_backup.DEFAULT_RESTART and dev is not None:
            await self._recheck_after_restart(device_id, user)

    async def _default_config_work(
        self,
        device_id: str,
        dev: Device,
        secret: str,
        typed: bool,
        work: dict[str, Any],
        step: Callable[[str], None],
    ) -> str:
        """Set the current setup as the default configuration of one device (or replace it),
        the part shared by its dialog (run_default_config) and a run of "Set default config"
        (_run_default_configs); the device is held as restarting by the caller. Identity of the
        device (another Shelly at its address is refused), then shelly_backup.default_config_create
        with secret. work holds the outcome as default_config_job does ("device", "replace",
        "user", "step", "ok", "error", "too_big", "back_s", "created", "stored", "store_error");
        step gets each step that begins. A typed password (typed) is stored afterwards while
        passwords are stored. A device that does not know the method is noted as unable to keep
        one (_note_unsupported; its stored password stays). Logged with the kind "config"
        (default_set / default_failed, never
        the password). Returns the severity of the outcome ("success" when set)."""
        try:
            info, _mac = await self._identity(device_id, dev)
            target = shelly_backup.Target(self.session, int(info["gen"]), dev["origin"], self._auth(device_id, dev))
            view, seconds = await shelly_backup.default_config_create(target, secret, step)
        except shelly_backup.DefaultConfigTooBig as err:
            work.update(error=str(err), too_big={"needed": err.needed, "limit": err.limit})
            self._default_failed(dev, work, "warning")
            return "warning"
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)
            work["error"] = _failure_text(err)
            severity = severity_of(err)
            self._default_failed(dev, work, severity)
            if isinstance(err, shelly_backup.MethodGoneError):
                self._note_unsupported(dev, "default_config")
                self.save()
            return severity
        except Exception as err:
            log.exception("%s: unexpected error while setting the default configuration", work["device"])
            work["error"] = unexpected_text(err)
            self._default_failed(dev, work, "error")
            return "error"
        self._keep_default_status(dev, view)
        work["stored"] = not typed  # the stored password was used: it stays stored
        if typed and self.default_config_passwords_kept:
            try:
                self.default_config_passwords.store(device_id, secret)
                work["stored"] = True
            except ShellyError as err:
                work["store_error"] = str(err)
        work.update(ok=True, back_s=seconds, created=view.get("created"))
        name = dev.get("name")
        log.info("%s: default configuration %s by %s", name, "replaced" if work["replace"] else "set", work["user"])
        self.events.add("config", event="default_set", device=name, replaced=work["replace"], user=work["user"])
        self.save()
        return "success"

    def _default_run_device(self, device_id: str) -> tuple[Device, str, bool, bool]:
        """A device of a run of default configurations at its turn: (device, password, typed,
        replace) – a device without a default configuration takes the password of the run
        (typed), one with a default configuration is replaced with its stored password. Raises
        the reason it is skipped (ShellyError, ValueError): the option was switched off, the
        device is removed, cannot keep one (Gen1 included) or its status is not known, other
        work blocks it, or it has one whose password is not stored here."""
        if not self.default_config_managed:
            raise ShellyError(DEFAULT_CONFIG_OFF)
        dev = self.devices.get(device_id)
        if dev is None:
            raise ShellyError("Device is not known anymore")
        if dev.get("removed"):
            raise ShellyError(DEFAULT_CONFIG_REMOVED)
        support = self.default_config_support(dev)
        if support is False:
            raise ShellyError(shelly_backup.DEFAULT_CONFIG_UNSUPPORTED)
        exists = self.default_config_view(device_id, dev)["exists"]
        if support is None or exists is None:
            raise ShellyError(DEFAULT_CONFIG_UNKNOWN)
        code = self.default_config_blocker(device_id, in_run=True)
        if code:
            raise ShellyError(self.block_text(code))
        if device_id in self._default_removing:
            raise ShellyError(DEFAULT_CONFIG_BUSY)
        if exists:
            stored = self.default_config_passwords.get(device_id) if self.default_config_passwords_kept else None
            if stored is None:
                raise ShellyError(DEFAULT_CONFIG_NO_PASSWORD)
            return dev, stored, False, True
        if self._run_password is None:
            raise ValueError(DEFAULT_PASSWORD_MISSING)  # it had one when the run was reserved
        return dev, self._run_password, True, False

    async def _run_default_configs(self, job: dict[str, Any], ids: list[str], user: str) -> None:
        """A reserved run of default configurations (KIND_DEFAULT_CONFIG): one device after the
        other (each restarts once), each one checked again at its turn (_default_run_device:
        skipped with the reason otherwise). The result per device goes to job["results"]
        ({"id", "device", "result": DEFAULT_RESULT_*, "severity", "detail", "too_big",
        "created"}), the running step to job["steps"]; a failure (also "too big") ends only its
        device. Each device is logged on its own (kind "config"); the run writes no run entry.
        The password of the run is forgotten at the end in any case. Devices that failed from
        their restart on are checked again once the run has ended (_recheck_after_restart)."""
        rechecks: list[str] = []
        new_stored = 0  # devices that took the typed password while it was stored
        try:
            for device_id in ids:
                result, recheck, stored = await self._default_config_turn(job, device_id, user)
                job["results"].append(result)
                job["done"] += 1
                new_stored += stored
                if recheck:
                    rechecks.append(device_id)
        finally:
            self._run_password = None
            job["steps"].clear()
            job["password_stored"] = bool(job.get("password_stored")) and new_stored > 0
            job["finished"] = True
        if rechecks:
            await asyncio.gather(*(self._recheck_after_restart(device_id, user) for device_id in rechecks))

    async def _default_config_turn(
        self, job: dict[str, Any], device_id: str, user: str
    ) -> tuple[dict[str, Any], bool, bool]:
        """One device of a run of default configurations: (result for job["results"], whether
        it failed from its restart on – its status is unknown, the device is checked again –,
        whether it took the typed password and it was stored). The device is held as
        restarting while it is set; a skipped device is logged as not set with the reason."""
        dev = self.devices.get(device_id) or {}
        name = str(dev.get("name") or "?")
        result: dict[str, Any] = {
            "id": device_id, "device": name, "result": DEFAULT_RESULT_SKIPPED, "severity": "warning", "detail": "",
            "too_big": None, "created": None,
        }  # fmt: skip
        replace = self.default_config_view(device_id, dev).get("exists") is True if dev else False
        work: dict[str, Any] = {
            "device": name, "replace": replace, "user": user, "step": None, "ok": None, "error": None,
            "too_big": None, "back_s": None, "created": None, "stored": False, "store_error": None,
        }  # fmt: skip
        try:
            dev, secret, typed, replace = self._default_run_device(device_id)
        except (ShellyError, ValueError) as err:
            work["error"] = result["detail"] = str(err)
            self._default_failed(None, work, "warning")
            return result, False, False
        work["replace"] = replace

        def step(name: str) -> None:
            """Progress of this device (the dialog shows the step of the running device)."""
            work["step"] = name
            job["steps"][device_id] = name

        ended = asyncio.Event()
        self.restarting[device_id] = ended  # nothing else reaches the device meanwhile
        try:
            severity = await self._default_config_work(device_id, dev, secret, typed, work, step)
        finally:
            if self.restarting.get(device_id) is ended:
                del self.restarting[device_id]
            ended.set()
            job["steps"].pop(device_id, None)
        if work["ok"]:
            result.update(
                result=DEFAULT_RESULT_REPLACED if replace else DEFAULT_RESULT_SET,
                severity="warning" if work["store_error"] else "success",
                detail=work["store_error"] or "", created=work["created"],
            )  # fmt: skip
            return result, False, typed and work["stored"] is True
        result.update(result=DEFAULT_RESULT_FAILED, severity=severity, detail=work["error"] or "",
                      too_big=work["too_big"])
        return result, work["step"] == shelly_backup.DEFAULT_RESTART, False

    async def _recheck_after_restart(self, device_id: str, user: str) -> None:
        """A default configuration that failed from its restart on (the device is released
        already): reserve a check of the device at once – the list shows it as waiting and
        nothing else starts on it –, wait DEFAULT_CONFIG_RECHECK_S, then check it, which reads
        the status of its default configuration again. Nothing if the check cannot be
        reserved now (a full check runs, or other work on the device: that work or the next
        check reads it). The device is in _rechecks until its check ended: a scheduled check
        due meanwhile waits for it (Checks.scan)."""
        try:
            self.reserve_check("device", device_id)
        except (ShellyError, ValueError) as err:
            log.info("Check after the failed default configuration skipped: %s", err)
            return
        self._rechecks.add(device_id)
        try:
            try:
                await asyncio.sleep(DEFAULT_CONFIG_RECHECK_S)
            except asyncio.CancelledError:
                self._end_device_check(device_id)  # app shutdown: release the reservation
                raise
            await self._reserved_device_check(device_id, user)
        finally:
            self._rechecks.discard(device_id)

    async def _reserved_device_check(self, device_id: str, user: str) -> None:
        """Run the reserved single check of a device (overridden by Checks with check_device);
        this layer has none, so the reservation is released."""
        self._end_device_check(device_id)
        log.debug("Check of %s for %s released: no check in this layer", device_id, user)

    def _default_failed(self, dev: Device | None, job: dict[str, Any], severity: str) -> None:
        """Log a default configuration that was not set (the error, never the password)."""
        job["ok"] = False
        name = job["device"]
        log.warning("%s: default configuration not set: %s", name, job["error"])
        self.events.add(
            "config", severity=severity, event="default_failed", device=name, replaced=job["replace"],
            error=job["error"], user=job["user"],
        )  # fmt: skip
        if dev is not None and job["step"] == shelly_backup.DEFAULT_RESTART:
            dev.get("default_config", {}).pop("status", None)  # unknown after the restart until the next read

    def default_config_job_view(self) -> dict[str, Any] | None:
        """The running or last setting of a default configuration for the dialog (no user name;
        "client": the browser that started it, which alone opens the result by itself)."""
        job = self.default_config_job
        return None if job is None else {k: v for k, v in job.items() if k != "user"}

    def clear_default_config_job(self) -> None:
        """The dialog showed the result of the finished default configuration: forget it."""
        if self.default_config_job is not None and self.default_config_job["finished"]:
            self.default_config_job = None

    async def remove_default_config(self, device_id: str, password: object, user: str) -> dict[str, Any]:
        """Remove the default configuration of the device (Sys.ClearDefaultConfig with its
        password; no restart) and forget its stored password. Returns the new view
        (default_config_view). ValueError without a password; ShellyError if it is not
        possible now or the device refuses (e.g. a wrong password: nothing changed; a device
        that does not know the method is noted as unable to keep one, _note_unsupported)."""
        dev = self._default_config_device(device_id)
        if self.default_config_view(device_id, dev)["exists"] is not True:
            raise ShellyError("No default configuration is set on this Shelly")
        secret, _typed = self._default_password_for(device_id, password)
        name = dev.get("name")
        self._default_removing.add(device_id)
        try:
            await self._identity(device_id, dev)
            target = self._target(device_id, dev)
            await shelly_backup.default_config_clear(target, secret)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)
            text = _failure_text(err)
            log.warning("%s: default configuration not removed: %s", name, text)
            self.events.add("config", severity=severity_of(err), event="default_remove_failed", device=name, error=text,
                            user=user)
            if isinstance(err, shelly_backup.MethodGoneError):
                self._note_unsupported(dev, "default_config")
                self.save()
            raise ShellyError(text) from None
        finally:
            self._default_removing.discard(device_id)
        self._keep_default_status(dev, {"exists": False, "created": None, "error": None,
                                        "max_size": self.default_config_view(device_id, dev)["max_size"]})
        with contextlib.suppress(TimeoutError, ShellyError, aiohttp.ClientError, OSError, ValueError):
            await self._read_default_config(device_id, dev)  # what the device reports now (best effort)
        self._forget_default_password(device_id)
        log.info("%s: default configuration removed by %s", name, user)
        self.events.add("config", event="default_removed", device=name, user=user)
        self.save()
        return self.default_config_view(device_id, dev)

    def _forget_default_password(self, device_id: str) -> None:
        """Remove the stored password of a device's default configuration; a write error is logged."""
        try:
            self.default_config_passwords.remove(device_id)
        except ShellyError as err:
            log.error("Stored password of a default configuration not deleted: %s", err)

    def _drop_default_passwords(self, user: str) -> None:
        """Delete the stored passwords of default configurations while they are not stored
        (option off, also at the start); logged with the count, a write error is logged."""
        try:
            count = self.default_config_passwords.clear()
        except ShellyError as err:
            log.error("Stored passwords of default configurations not deleted: %s", err)
            return
        if count:
            log.info("%d stored password(s) of default configurations deleted by %s", count, user)
            self.events.add("config", event="default_passwords_deleted", count=count, device=None, user=user)

    def _moved_device(self, old: str, new: str) -> None:
        """Hook after a device moved to a new device ID (see Checks._readopt_removed and the
        merge of a Shelly listed twice): the stored password of its default configuration
        moves with it (an entry of the kept ID wins); a failure is logged. The Schedules
        layer also updates the schedules that name it."""
        try:
            self.default_config_passwords.rename(old, new)
        except ShellyError as err:
            log.warning("Stored password of a default configuration not moved: %s", err)

    def _forgotten_device(self, device_id: str, name: str, user: str) -> None:
        """See DeviceSettings._forgotten_device: the stored password of its default configuration goes with it."""
        super()._forgotten_device(device_id, name, user)
        self._forget_default_password(device_id)

    # ------------------------------------------------------------------------------------------ Restoring

    def _restore_subject(self, backup_id: str, target: object = None) -> tuple[dict[str, Any], str, Device]:
        """(entry, device ID, device) of a backup that could be restored now to its target
        device: an app backup only to its own listed device (target None or its ID), a device
        backup to the target (None: its own listed device) if _target_refusal allows it; and
        nothing else works on the target (see _settings_device). ValueError for a target that
        is no listed device or not allowed for an app backup, ShellyError otherwise."""
        entry = self._stored(backup_id)
        own = self._device_by_mac(entry["mac"])
        native = entry.get("kind") == backup_store.KIND_NATIVE
        if target is not None and (not isinstance(target, str) or target not in self.devices):
            raise ValueError(TARGET_INVALID)
        if target is None and own is None:
            if native:
                raise ValueError(TARGET_MISSING)
            raise ShellyError("The device of this backup is no longer listed – it can only be downloaded or deleted")
        device_id = target if isinstance(target, str) else own[0] if own is not None else ""
        own_target = own is not None and own[0] == device_id
        if not native and not own_target:
            raise ValueError(TARGET_APP_OWN)
        if self.checking:
            raise ShellyError("Check in progress – please try again afterwards")
        if native:
            refusal = self._target_refusal(entry, self.devices[device_id], own_target)
            if refusal is not None:
                raise ShellyError(refusal)
        return entry, device_id, self._settings_device(device_id)

    def _target_refusal(self, entry: dict[str, Any], dev: Device, own: bool) -> str | None:
        """Why a device backup cannot be restored to this listed device (None: it can): a
        device removed from Home Assistant never; its own device (own: the MAC address of the
        backup) otherwise always – the check list reads model and firmware live –; another
        device only if it is of the model and generation of the backup and can make device
        backups for sure (native_support True, the rule of the lists)."""
        if dev.get("removed"):
            return TARGET_REMOVED
        if own:
            return None
        if not dev.get("gen") or not self._same_model(entry, dev):
            return TARGET_OTHER_MODEL
        if self.native_support(dev) is not True:
            return TARGET_UNSUPPORTED
        return None

    def restore_targets(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """The listed devices a device backup can be restored to (see _target_refusal):
        [{"id", "name", "own"}], its own device first, then by name. Nothing is read from a
        device; busy devices are named (the restore then says why it cannot start now)."""
        own = self._device_by_mac(entry["mac"])
        own_id = own[0] if own is not None else None
        rows = [
            {"id": device_id, "name": dev.get("name"), "own": device_id == own_id}
            for device_id, dev in self.devices.items()
            if self._target_refusal(entry, dev, device_id == own_id) is None
        ]
        rows.sort(key=lambda row: (not row["own"], str(row["name"] or "").casefold()))
        return rows

    @staticmethod
    def _other_device(entry: dict[str, Any], mac: object, model: object) -> dict[str, Any] | None:
        """None if a backup belongs to the device with this MAC address and model;
        else both identities (a backup is only ever restored to its own device)."""
        same_model = not entry.get("model") or not model or entry["model"] == model
        if entry["mac"] == normalize_mac(mac) and same_model:
            return None
        return {
            "backup_mac": entry["mac"],
            "backup_model": entry.get("model"),
            "device_mac": normalize_mac(mac),
            "device_model": model,
        }

    async def _restore_info(self, device_id: str, dev: Device, seen: list[str] | None = None) -> dict[str, Any]:
        """device_info of the listed device a restore reads or writes. Another device at its
        address (another MAC address than the known one or another generation, see
        refuse_other) is refused with OtherDeviceError at its /shelly answer, before any
        credentials are sent – also a device that leaves out the fields that would need
        Shelly.GetDeviceInfo. seen: gets the MAC address the /shelly answer reported."""

        def identity(gen: int, _shelly_id: str | None, mac: str) -> None:
            """Note the reported MAC address, then refuse another device (see refuse_other)."""
            if seen is not None:
                seen.append(mac)
            refuse_other(dev, gen, mac)

        return await shelly.device_info(self.session, dev["origin"], self._auth_for(device_id), identity)

    async def preview_restore(self, backup_id: str, target: object = None) -> dict[str, Any]:
        """Step 1 of a restore: read the device and compare it with the backup.
        Nothing is changed. Returns {"backup", "device", "reachable", "error",
        "other", "fw_differs", "protection", "parts"}: other = both identities if the
        device at the address is not the one of the backup (then nothing else is
        compared); parts = [{"part", "rows", "skipped"}] in the order they are
        written (the network settings last); protection = "same" or "differs" (the
        password protection is never restored), None if unknown. target: the device to
        restore to (see _restore_subject; a device backup: see _preview_native)."""
        entry = self._stored(backup_id)
        if entry.get("kind") == backup_store.KIND_NATIVE:
            return await self._preview_native(entry, target)
        entry, device_id, dev = self._restore_subject(backup_id, target)
        # The backup is read and its shape checked before any request goes to the device
        _meta, data = self.backups.load(backup_id)
        if not shelly_backup.well_formed(entry["gen"], data):
            raise ShellyError(NOT_WELL_FORMED)
        answer: dict[str, Any] = {
            "backup": self._entry_view(entry),
            "device": {"id": device_id, "name": dev.get("name"), "model": dev.get("model"), "gen": dev.get("gen")},
            "reachable": True,
        }
        seen: list[str] = []  # MAC address of the /shelly answer
        try:
            info = await self._restore_info(device_id, dev, seen)
            answer["device"]["version"] = info.get("version")
            answer["other"] = self._other_device(entry, info.get("mac"), info.get("model"))
            if answer["other"] is not None or int(info["gen"]) != entry["gen"]:
                answer["other"] = answer["other"] or self._other_device({**entry, "mac": ""}, info.get("mac"), None)
                return answer
            target = shelly_backup.Target(self.session, entry["gen"], dev["origin"], self._auth(device_id, dev))
            current = await shelly_backup.read(target)
        except OtherDeviceError:
            # Refused at its /shelly answer (see _restore_info): both identities, its model is not read
            mac = seen[-1] if seen else None
            other = self._other_device(entry, mac, None)
            answer["other"] = other or self._other_device({**entry, "mac": ""}, mac, None)  # another generation
            return answer
        except (TimeoutError, aiohttp.ClientError, OSError, KeyError) as err:
            answer.update(reachable=False, error=_failure_text(err))
            return answer
        try:
            diff = shelly_backup.compare(entry["gen"], data, current)
        except RecursionError:
            raise ShellyError(TOO_DEEP) from None
        order = shelly_backup.GEN2_PARTS if entry["gen"] >= 2 else shelly_backup.GEN1_PARTS
        answer["fw_differs"] = bool(entry.get("fw")) and entry["fw"] != info.get("version")
        stored, now = data.get("protected"), info.get("auth_enabled")
        if isinstance(stored, bool) and isinstance(now, bool):
            answer["protection"] = "same" if stored == now else "differs"
        answer["parts"] = [
            {"part": part, "rows": shelly_backup.public_rows(diff[part]["rows"]), "skipped": diff[part]["skipped"]}
            for part in order
        ]
        return answer

    @staticmethod
    def _sealed_match(entry: dict[str, Any], meta: dict[str, Any]) -> None:
        """The file of a backup holds the backup its list entry names: the sealed meta data
        agree with the entry in SEALED_FIELDS (a restore checks the device against the entry);
        ShellyError SEALED_MISMATCH otherwise."""
        sealed = backup_store.clean_meta(meta)
        if any(sealed.get(field) != entry.get(field) for field in SEALED_FIELDS):
            raise ShellyError(SEALED_MISMATCH)

    @staticmethod
    def _same_model(entry: dict[str, Any], info: dict[str, Any]) -> bool:
        """True if the device (device_info) is of the model and generation of a backup."""
        return (
            int(info["gen"]) == entry["gen"]
            and (not entry.get("model") or entry["model"] == info.get("model"))
            and (not entry.get("type") or entry["type"] == info.get("type"))
        )

    @staticmethod
    def _same_device(entry: dict[str, Any], info: dict[str, Any]) -> bool:
        """True if a device backup is restored to the device it was made on (device_info of the
        target): its MAC address, and not uploaded (backup_store.REASON_UPLOADED: a ZIP file
        from outside is assigned to a device, but where it was made cannot be checked)."""
        return entry["mac"] == normalize_mac(info.get("mac")) and entry.get("reason") != backup_store.REASON_UPLOADED

    @staticmethod
    def _answers_other(dev: Device, info: dict[str, Any]) -> bool:
        """True if the device that answers at the address of a listed device (device_info) is
        not that device: another MAC address than the known one (unknown: never) or another
        generation (see answers_other)."""
        return answers_other(dev, info.get("gen"), info.get("mac"))

    async def _preview_native(self, entry: dict[str, Any], target: object) -> dict[str, Any]:
        """Step 1 of restoring a device backup to the target device (None: its own listed
        device, see _restore_subject): targets (restore_targets: the choice of the dialog) and
        the check list of the target – the device (the one of the backup, or another device of
        the same model: allowed, same_device False), its firmware (supported: it can restore a
        device backup), reachable, and whether the key is stored in this app (key_stored; else
        it must be entered). Nothing is changed. other: both identities if the device is of
        another model (nothing can be restored). Without a target and with its own device no
        longer listed (or removed), device is None: the dialog asks for the target first.
        A target that cannot be restored to now (see _check_native_target) raises ShellyError;
        without a target (its own device) the answer names it as refusal instead, so the
        dialog still offers the choice of another device."""
        answer: dict[str, Any] = {
            "backup": self._entry_view(entry),
            "native": True,
            "targets": self.restore_targets(entry),
            "key_stored": self.keys_stored and self.backup_keys.has(entry["id"]),
            "device": None,
            "reachable": True,
        }
        own = self._device_by_mac(entry["mac"])
        if target is None and (own is None or own[1].get("removed")):
            return answer
        if target is not None or own is None:
            return await self._check_native_target(entry, target, answer)
        try:
            return await self._check_native_target(entry, None, answer)
        except ShellyError as err:
            dev = own[1]
            answer["device"] = {"id": own[0], "name": dev.get("name"), "model": dev.get("model"), "gen": dev.get("gen")}
            answer["refusal"] = str(err)
            return answer

    async def _check_native_target(
        self, entry: dict[str, Any], target: object, answer: dict[str, Any]
    ) -> dict[str, Any]:
        """The check list of _preview_native for the target device, added to answer. Raises
        ShellyError if the target cannot be restored to now (_restore_subject), if its
        certificate needs a review or if another device answers at its address (TARGET_FOREIGN:
        a restore goes only to the device chosen)."""
        _entry, device_id, dev = self._restore_subject(entry["id"], target)
        answer["device"] = {"id": device_id, "name": dev.get("name"), "model": dev.get("model"), "gen": dev.get("gen")}
        try:
            info = await self._restore_info(device_id, dev)
            answer["device"]["version"] = info.get("version")
            foreign = self._answers_other(dev, info)
            if not foreign and not self._same_model(entry, info):
                answer["other"] = self._other_device({**entry, "mac": ""}, info.get("mac"), info.get("model"))
                return answer
            if not foreign:
                answer["same_device"] = self._same_device(entry, info)
                target = shelly_backup.Target(self.session, int(info["gen"]), dev["origin"], self._auth(device_id, dev))
                capable = shelly_backup.native_capable(int(info["gen"]), info.get("version"), dev.get("battery"))
                answer["supported"] = capable and await shelly_backup.native_supported(target)
        except CERTIFICATE_ERRORS:
            raise  # as for an app backup: the certificate needs a review first (the API names it)
        except OtherDeviceError:
            raise ShellyError(TARGET_FOREIGN) from None  # refused at its /shelly answer (see _restore_info)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            answer.update(reachable=False, error=_failure_text(err))
            return answer
        if foreign:
            raise ShellyError(TARGET_FOREIGN)
        return answer

    def reserve_restore(
        self,
        backup_id: str,
        parts: object,
        network_acknowledged: object,
        user: str,
        key: object = None,
        erase_acknowledged: object = None,
        target: object = None,
    ) -> None:
        """Step 2 of a restore: check the request and reserve the restore
        synchronously, before its background task starts. parts: the parts to restore
        (shelly_backup.GEN2_PARTS / GEN1_PARTS); "network" only together with
        network_acknowledged True – the user stated to know that the device can become
        unreachable. A device backup has no parts: erase_acknowledged must be True (the
        device is erased and restarts at once) and key the key of the backup, unless it is
        stored in this app (then the stored one is used); the key is kept in memory for the
        restore only. target: the device to restore to (see _restore_subject; None: the own
        device of the backup). ValueError for an invalid request, ShellyError if it cannot run now."""
        entry, device_id, dev = self._restore_subject(backup_id, target)
        own = self._device_by_mac(entry["mac"])
        native = entry.get("kind") == backup_store.KIND_NATIVE
        chosen: list[str] = []
        secret: str | None = None
        if native:
            if erase_acknowledged is not True:
                raise ValueError("Erasing the device is not confirmed")
            stored = self.backup_keys.get(backup_id) if self.keys_stored else None
            secret = stored or shelly_backup.native_key(key)
        else:
            allowed = shelly_backup.GEN2_PARTS if entry["gen"] >= 2 else shelly_backup.GEN1_PARTS
            if (
                not isinstance(parts, list)
                or not parts
                or len(set(parts)) != len(parts)
                or any(part not in allowed for part in parts)
            ):
                raise ValueError("parts: the parts to restore expected")
            if shelly_backup.PART_NETWORK in parts and network_acknowledged is not True:
                raise ValueError("Restoring the network settings is not confirmed")
            chosen = [part for part in allowed if part in parts]
        if self.restoring:
            raise ShellyError("Another backup is being restored – please wait")
        if self.schedule_running is not None:
            raise ShellyError(f"Schedule “{self.schedule_running}” is running – please try again afterwards")
        if self.backup_job is not None and not self.backup_job["finished"]:
            raise ShellyError("A backup run is in progress – please try again afterwards")
        steps = (
            [shelly_backup.NATIVE_UPLOAD, shelly_backup.NATIVE_RESTORE, shelly_backup.NATIVE_WAIT]
            if native
            else [*chosen, shelly_backup.STEP_VERIFY]
        )
        self.restoring.add(device_id)
        self._restore_key = secret
        self.restore_job = {
            "device": device_id,
            "name": dev.get("name"),
            "backup": backup_id,
            "backup_at": entry["at"],
            "kind": entry.get("kind"),
            "parts": chosen,
            # What the progress view lists; a restart is added when the device asks for one
            "steps": ["backup", *steps],
            "step": "backup",
            "finished": False,
            "result": None,
            "error": None,
            "safety": None,  # time of the backup "Before restore"
            # Name of the backup's device when it is restored to another device (named in the log)
            "backup_device": None if own is not None and own[0] == device_id else entry.get("device"),
            "user": user,
        }

    async def run_restore(self) -> None:
        """Carry out the reserved restore: identity of the device, backup "Before
        restore", writing the chosen parts, reading back (see shelly_backup.restore).
        The outcome is kept in restore_job for the dialog and written to the log."""
        job = self.restore_job
        if job is None or job["finished"]:
            return
        device_id, user = job["device"], job["user"]
        dev = self.devices.get(device_id) or {}
        entry = self.backups.get(job["backup"]) or {}

        def step(name: str) -> None:
            """Progress for the dialog."""
            if name not in job["steps"]:
                job["steps"].insert(len(job["steps"]) - 1, name)
            job["step"] = name

        try:
            if job.get("kind") == backup_store.KIND_NATIVE:
                await self._restore_native(device_id, dev, entry, job, step)
                return
            try:
                info = await self._restore_info(device_id, dev)
            except OtherDeviceError:
                raise ShellyError(OTHER_NOT_RESTORED) from None  # refused at its /shelly answer
            if self._other_device(entry, info.get("mac"), info.get("model")) or int(info["gen"]) != entry["gen"]:
                raise ShellyError(OTHER_NOT_RESTORED)
            self._pin_accepted(dev)
            meta, data = self.backups.load(job["backup"])
            self._sealed_match(entry, meta)
            if not shelly_backup.well_formed(entry["gen"], data):
                raise ShellyError(NOT_WELL_FORMED)  # before the backup "Before restore": nothing is changed
            try:
                safety = await self._backup(device_id, dev, "restore", user=user, spare=job["backup"])
            except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
                raise ShellyError(
                    f"The backup before the restore failed – nothing was restored: {_failure_text(err)}"
                ) from None
            job["safety"] = safety["at"] if safety else None
            result = await shelly_backup.restore(self._target(device_id, dev), data, job["parts"], step)
            job["result"] = result
            self._log_restore(dev, entry, job, result)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)  # a certificate that needs a review: keep the presented one
            self._restore_failed(dev, entry, job, _failure_text(err))
        except asyncio.CancelledError:
            # The app stops: the restore ends here, but not without its log entry
            if job["result"] is None and job["error"] is None:
                self._restore_failed(dev, entry, job, RESTORE_STOPPED)
            raise
        except Exception as err:
            # An error no code path expects must not leave the device "restoring"
            log.exception("%s: unexpected error while restoring a backup", dev.get("name"))
            self._restore_failed(dev, entry, job, unexpected_text(err))
        finally:
            self.restoring.discard(device_id)
            self._restore_key = None
            job["finished"] = True
            if job["result"] is not None and job["result"]["confirmed"]:
                await self._read_settings(device_id, dev, extended=True)  # the app shows what the device holds now
            self.save()

    async def _restore_native(
        self, device_id: str, dev: Device, entry: dict[str, Any], job: dict[str, Any], step: Callable[[str], None]
    ) -> None:
        """Restore a device backup (see reserve_restore) to the chosen device: the device that
        answers must be that device (its known MAC address) and of the model of the backup
        (another device of that model is allowed), the file must hold the backup of its list
        entry, and the manifest of the archive must name the model and app of the device (a
        missing one stops it), then its app backup "Before restore" (no restart; refused like
        any backup if another device answers), the upload within DEVICE_RUN_S (else UPLOAD_SLOW; the manifest the
        device reads must not name another model or app), Sys.RestoreBackup with the key and the wait for the
        device (see shelly_backup.native_restore). The result {"native", "same_device",
        "outcome", "restart", "confirmed", "parts", "lost"} is kept in the job and logged (with
        the block size of the upload); errors are raised to run_restore."""
        try:
            info = await self._restore_info(device_id, dev)
        except OtherDeviceError:
            raise ShellyError(OTHER_NOT_RESTORED) from None  # refused at its /shelly answer (see _restore_info)
        if self._answers_other(dev, info):  # only the chosen device is restored, never one that took its address
            raise ShellyError(OTHER_NOT_RESTORED)
        if not self._same_model(entry, info):
            raise ShellyError("Another model answers at the address – nothing was restored")
        self._pin_accepted(dev)
        meta, data = self.backups.load(job["backup"])
        self._sealed_match(entry, meta)
        archive = backup_store.native_archive(data)
        if shelly_backup.native_refused(archive, f"{dev.get('name')}: restore"):
            raise ShellyError(shelly_backup.NATIVE_PLAIN)
        packed = shelly_backup.native_manifest(archive)
        for field, own in (("model", info.get("model")), ("app_name", info.get("type"))):
            if not isinstance(packed.get(field), str) or not packed[field] or not own:
                raise ShellyError(MODEL_UNKNOWN)
            if packed[field] != own:
                named = shelly.plain(packed[field], 64)
                raise ShellyError(OTHER_MODEL.format(model=named))
        try:
            safety = await self._backup(device_id, dev, "restore", user=job["user"], spare=job["backup"])
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            raise ShellyError(
                f"The backup before the restore failed – nothing was restored: {_failure_text(err)}"
            ) from None
        job["safety"] = safety["at"] if safety else None
        target = shelly_backup.Target(self.session, int(info["gen"]), dev["origin"], self._auth(device_id, dev))
        step(shelly_backup.NATIVE_UPLOAD)
        # A device that takes the blocks ever so slowly (up to four passes after HTTP 413)
        # cannot hold the restore: the upload stops after DEVICE_RUN_S with UPLOAD_SLOW, before
        # the restore command is sent (a request without an answer stays "not reachable")
        limit = asyncio.timeout(DEVICE_RUN_S)
        try:
            async with limit:
                manifest, block = await shelly_backup.native_upload(target, archive)
        except TimeoutError:
            if not limit.expired():
                raise
            raise ShellyError(UPLOAD_SLOW) from None
        for field, own in (("model", info.get("model")), ("app_name", info.get("type"))):
            if manifest.get(field) and own and manifest[field] != own:
                raise ShellyError(OTHER_MODEL.format(model=manifest[field]))
        step(shelly_backup.NATIVE_RESTORE)
        outcome, back = await shelly_backup.native_restore(target, self._restore_key, step)
        self._restore_key = None
        same = self._same_device(entry, info)
        confirmed = outcome == shelly_backup.NATIVE_CONFIRMED
        if confirmed:
            problem, severity = None, "success"
        elif outcome == shelly_backup.NATIVE_NOT_SENT:
            problem, severity = shelly_backup.NATIVE_UNSENT, "error"
        elif back:
            problem, severity = shelly_backup.NATIVE_NO_RESTART, "warning"
        else:
            problem, severity = shelly_backup.NATIVE_GONE, "error"
        job["result"] = {
            "native": True, "same_device": same, "outcome": outcome, "restart": confirmed, "confirmed": confirmed,
            "parts": [], "lost": None if back else shelly_backup.NATIVE_GONE, "running": None,
        }  # fmt: skip
        source = job.get("backup_device")
        log.info(
            "%s: restore of the device backup of %s%s by %s (uploaded in blocks of %d bytes): %s", dev.get("name"),
            timetable.local_text(entry["at"], self.tz), f" (made on {source})" if source else "", job["user"], block,
            problem or "confirmed",
        )  # fmt: skip
        self.events.add(
            "backup", severity=severity, event="restored", device=dev.get("name"), backup_at=entry["at"],
            type=backup_store.KIND_NATIVE, other_device=None if same else True, backup_device=source,
            outcome=outcome, error=problem, user=job["user"],
        )  # fmt: skip

    def _restore_failed(self, dev: Device, entry: dict[str, Any], job: dict[str, Any], text: str) -> None:
        """A restore that ended with an error before its result."""
        job["error"] = text
        log.warning("%s: restoring the backup failed: %s", dev.get("name"), text)
        self.events.add(
            "backup", ok=False, event="restore_failed", device=dev.get("name"), backup_at=entry.get("at"),
            restored=job["parts"], backup_device=job.get("backup_device"), error=clip(text, 300), user=job["user"],
        )  # fmt: skip

    def _log_restore(self, dev: Device, entry: dict[str, Any], job: dict[str, Any], result: dict[str, Any]) -> None:
        """Log entry of a finished restore: the parts, the number of changes and what
        was not applied (keys of the settings only, never their values)."""
        changes = sum(part["total"] for part in result["parts"])
        findings = [
            {"part": part["part"], "key": clip(row["key"], 120), "error": clip(row.get("error"), 200) or None}
            for part in result["parts"]
            for row in part["open"]
        ]
        if not result["confirmed"]:
            severity = "error"
        elif findings or result["restart"] is False:
            severity = "warning"
        else:
            severity = "success"
        log.info(
            "%s: backup of %s restored by %s (%s; %d changes, %d not applied)",
            dev.get("name"), timetable.local_text(entry["at"], self.tz), job["user"], ", ".join(job["parts"]),
            changes, len(findings),
        )  # fmt: skip
        self.events.add(
            "backup", severity=severity, event="restored", device=dev.get("name"), backup_at=entry["at"],
            restored=job["parts"], changes=changes, not_applied=len(findings), findings=findings[:100] or None,
            confirmed=result["confirmed"], restart=result["restart"], error=result["lost"], user=job["user"],
        )  # fmt: skip

    def clear_restore(self) -> None:
        """The dialog showed the result of the finished restore: forget it."""
        if self.restore_job is not None and self.restore_job["finished"]:
            self.restore_job = None

    def restore_view(self) -> dict[str, Any] | None:
        """The running or last restore for the dialog (no user name)."""
        job = self.restore_job
        return None if job is None else {key: value for key, value in job.items() if key != "user"}

    # -------------------------------------------------------------------------------- Download and import

    async def prepare_backup_download(self, backup_id: str, user: str = "unknown") -> dict[str, Any]:
        """Step 1 of a download: generate the password of the file and derive its key
        (in a worker thread: scrypt takes a moment). The password is returned once and
        kept nowhere; the file encrypted with it waits in memory for the download
        (DOWNLOAD_TTL_S, until DOWNLOAD_GRACE_S after it was sent completely once –
        use_backup_download). Returns
        {"token", "password", "filename", "size", "expires_in"}."""
        entry = self._stored(backup_id)
        if entry.get("kind") == backup_store.KIND_NATIVE:
            return self._prepare_native_download(entry, user)
        password = store_transfer.generate_password()
        salt = secrets.token_bytes(backup_store.SALT_BYTES)
        key = await asyncio.to_thread(backup_store.derive_key, password, salt)
        try:
            blob = await asyncio.to_thread(self.backups.sealed_copy, dict(entry), key, salt)
        except BackupError as err:
            raise ShellyError(str(err)) from None
        known = self._device_by_mac(entry["mac"])
        day = timetable.local_text(entry["at"], self.tz)[:10]
        filename = _file_name(known[1] if known else {"name": entry.get("device")}, entry, day)
        prepared = {
            "blob": blob,
            "filename": filename,
            "device": known[1].get("name") if known else entry.get("device"),
            "backup_at": entry["at"],
            "user": user,
        }
        return {
            "token": self._backup_download.create(prepared, DOWNLOAD_TTL_S),
            "password": password,
            "filename": filename,
            "size": len(blob),
            "expires_in": DOWNLOAD_TTL_S,
        }

    def _prepare_native_download(self, entry: dict[str, Any], user: str) -> dict[str, Any]:
        """Download of a device backup: the archive of the device as it is (encrypted with
        the key of the device, no password of this app), its token used like the others.
        Returns {"token", "filename", "size", "expires_in", "kind", "key"} (key: the key
        is stored in this app and can be shown – never the key itself)."""
        try:
            _meta, data = self.backups.load(entry["id"])
            archive = backup_store.native_archive(data)
        except BackupError as err:
            raise ShellyError(str(err)) from None
        if shelly_backup.native_refused(archive, f"{entry.get('device')}: download"):
            raise ShellyError(shelly_backup.NATIVE_PLAIN)
        known = self._device_by_mac(entry["mac"])
        day = timetable.local_text(entry["at"], self.tz)[:10]
        filename = _file_name(known[1] if known else {"name": entry.get("device")}, entry, day)
        prepared = {
            "blob": archive,
            "filename": filename,
            "device": known[1].get("name") if known else entry.get("device"),
            "backup_at": entry["at"],
            "user": user,
        }
        return {
            "token": self._backup_download.create(prepared, DOWNLOAD_TTL_S),
            "filename": filename,
            "size": len(archive),
            "expires_in": DOWNLOAD_TTL_S,
            "kind": backup_store.KIND_NATIVE,
            "key": self.keys_stored and self.backup_keys.has(entry["id"]),
        }

    def use_backup_download(self, token: object) -> tuple[bytes, str]:
        """Step 2: (content, file name) of the download prepared with token, for one request
        of it (manager_core.Pending.use: the token stays until DOWNLOAD_GRACE_S after the file
        was sent completely once – backup_download_sent –, at most DOWNLOAD_REQUESTS requests;
        another token is refused and leaves it). Logged and an event at the first request only."""
        pending = self._backup_download.use(token)
        if pending is None:
            raise ShellyError(DOWNLOAD_EXPIRED)
        if first_request(pending):
            log.info("%s: backup downloaded by %s", pending["device"], pending["user"])
            self.events.add(
                "backup", event="downloaded", device=pending["device"], backup_at=pending["backup_at"],
                user=pending["user"],
            )  # fmt: skip
        return pending["blob"], pending["filename"]

    def backup_download_sent(self, token: object) -> None:
        """The download of token was sent completely: its token serves its remaining requests
        manager_core.DOWNLOAD_GRACE_S more, then it is used up (Pending.sent; a later one is refused)."""
        self._backup_download.sent(token)

    async def stage_backup_import(
        self, device_id: str, chunks: AsyncIterator[bytes], length: int | None
    ) -> dict[str, Any]:
        """Step 1 of an import for a device: take the file (at most
        backup_store.MAX_FILE) into memory and look at its header. A file that starts like a
        ZIP file (ZIP_SIGNATURE) is a device backup (at most shelly_backup.NATIVE_MAX, no
        password); any other must be a backup file of this app with a password seal. Nothing
        is stored; a file staged before is dropped. Returns {"token", "size", "native"}.
        Refused while the list of the backups could not be read
        (backup_store.BackupStore.check_marks)."""
        if device_id not in self.devices:
            raise KeyError(device_id)
        self.backups.check_marks()
        too_large = "The file is too large for a backup"
        if length is not None and length > backup_store.MAX_FILE:
            raise ValueError(too_large)
        self._backup_import.drop()
        parts: list[bytes] = []
        size = 0
        async for chunk in chunks:
            size += len(chunk)
            if size > backup_store.MAX_FILE:
                raise ValueError(too_large)
            parts.append(chunk)
        blob = b"".join(parts)
        native = blob.startswith(ZIP_SIGNATURE)
        if native:
            if len(blob) > shelly_backup.NATIVE_MAX:
                raise ValueError(too_large)
        else:
            header, _offset = backup_store.read_header(blob)
            backup_store.password_salt(header)  # a file without a password seal is refused here already
        staged = {"device": device_id, "blob": blob, "checked": None, "native": native}
        token = self._backup_import.create(staged, IMPORT_TTL_S)
        return {"token": token, "size": len(blob), "native": native}

    def _staged_backup(self, token: object) -> dict[str, Any]:
        """The staged backup file with this token; ShellyError if it expired (another
        token is refused and leaves it, see Pending)."""
        staged = self._backup_import.get(token)
        if staged is None:
            raise ShellyError("The file is no longer available – please choose it again")
        return staged

    async def check_backup_import(self, token: object, password: object) -> dict[str, Any]:
        """Step 2: open the staged file with its password and check it: the seal
        (password and unchanged content), the device (MAC address and model of the
        device the import was started for, as known from its last check – nothing is
        requested from the device) and whether the backup is stored already. Returns
        {"backup", "other", "known"}; the import is possible if other is None and known
        is False. A staged device backup (ZIP file) needs no password: see _check_native_import."""
        staged = self._staged_backup(token)
        if staged.get("native"):
            return await self._check_native_import(staged)
        text = store_transfer.normalize_password(password)
        header, _offset = backup_store.read_header(staged["blob"])
        key = await asyncio.to_thread(backup_store.derive_key, text, backup_store.password_salt(header))
        meta, data = backup_store.open_sealed(key, staged["blob"], WRONG_FILE_PASSWORD)
        clean = backup_store.clean_imported(meta, data)
        dev = self.devices.get(staged["device"]) or {}
        other = self._other_device(clean, dev.get("mac"), dev.get("model"))
        known = self.backups.known(clean)
        staged["checked"] = None if other or known else (clean, data)
        self._backup_import.renew()  # the confirmation gets the full time
        return {
            # As it is listed after the import: with both marks
            "backup": {**self._entry_view(clean), "size": len(staged["blob"]), "kept": True, "imported": True},
            "other": other,
            "known": known,
        }

    async def _check_native_import(self, staged: dict[str, Any]) -> dict[str, Any]:
        """Step 2 for a device backup (a ZIP file a Shelly wrote, made anywhere): it must be
        encrypted (shelly_backup.native_refused, else ShellyError NATIVE_PLAIN), the model and
        app its manifest names must be those of the device the import was started for (as
        known from its last check, nothing is requested from the device), and it must not be
        stored for this device already (same content, or same time and content). Only the
        directory and the manifest of the archive are read (in a worker thread), nothing is
        unpacked or decrypted.
        It is assigned to that device: its MAC address and generation, reason
        backup_store.REASON_UPLOADED (its origin cannot be checked; a restore never counts it
        as the same device), the firmware and time of the manifest ("created_at"; missing,
        not a whole number or more than backup_store.MAX_AHEAD_S ahead: the time of the
        import). Returns {"backup", "native": True, "model", "other": None, "known"}; model is
        None if the model fits, else {"unknown", "backup_model", "backup_type",
        "device_model", "device_type"} (unknown: one of them or the identity of the device is
        not known); the import is possible if model is None and known is False."""
        archive = staged["blob"]
        dev = self.devices.get(staged["device"]) or {}
        if await asyncio.to_thread(shelly_backup.native_refused, archive, f"{dev.get('name') or '?'}: import"):
            raise ShellyError(shelly_backup.NATIVE_PLAIN)
        manifest = await asyncio.to_thread(shelly_backup.native_manifest, archive)
        packed = {
            field: shelly.plain(manifest[field], 64) or None if isinstance(manifest.get(field), str) else None
            for field in ("model", "app_name", "fw_ver")
        }
        created = manifest.get("created_at")
        at = int(time.time())
        if isinstance(created, int) and not isinstance(created, bool) and 0 < created <= at + backup_store.MAX_AHEAD_S:
            at = created
        mac, gen = normalize_mac(dev.get("mac")), dev.get("gen")
        meta = {
            "id": secrets.token_hex(8), "at": at, "reason": backup_store.REASON_UPLOADED, "note": None,
            "kind": backup_store.KIND_NATIVE, "mac": mac, "gen": gen, "device": dev.get("name"),
            "model": dev.get("model"), "type": dev.get("type"), "fw": packed["fw_ver"], "parts": {"settings": True},
        }  # fmt: skip
        own = (dev.get("model"), dev.get("type"))
        known_device = mac is not None and isinstance(gen, int) and not isinstance(gen, bool) and gen >= 2
        unknown = not (known_device and packed["model"] and packed["app_name"] and all(own))
        model = None
        if unknown or (packed["model"], packed["app_name"]) != own:
            model = {
                "unknown": unknown, "backup_model": packed["model"], "backup_type": packed["app_name"],
                "device_model": own[0], "device_type": own[1],
            }  # fmt: skip
        known, checked = False, None
        if model is None:
            data = backup_store.native_data(archive)
            meta = await asyncio.to_thread(backup_store.clean_imported, meta, data)
            known = self.backups.known(meta) or any(
                (e["mac"], e["digest"]) == (meta["mac"], meta["digest"]) for e in self.backups.entries
            )
            checked = None if known else (meta, data)
        staged["checked"] = checked
        self._backup_import.renew()  # the confirmation gets the full time
        return {
            # As it is listed after the import: with both marks
            "backup": {**self._entry_view(meta), "size": len(archive), "kept": True, "imported": True},
            "native": True,
            "model": model,
            "other": None,
            "known": known,
        }

    def confirm_backup_import(self, token: object, user: str = "unknown", key: object = None) -> dict[str, Any]:
        """Step 3: store the checked file as a backup of its device, encrypted with
        the key of this app and marked as imported and kept (the retention does not
        remove it). Nothing is changed on the device. Logged. key: for a device backup
        while keys are stored (option backup_keys_store), its key as entered (optional:
        empty or None stores none; checked like at a restore, shelly_backup.native_key –
        whether it fits shows only at the restore); stored with the backup, and if it
        cannot be stored the backup is discarded (KEY_NOT_STORED). Ignored otherwise."""
        staged = self._staged_backup(token)
        if staged["checked"] is None:
            raise ShellyError("The file has not been checked, or it cannot be imported")
        clean, data = staged["checked"]
        entered = key is not None and (not isinstance(key, str) or bool(key.strip()))  # empty: no key
        wanted = staged.get("native") and self.keys_stored and entered
        device_key = shelly_backup.native_key(key) if wanted else None  # anything but text: ValueError
        self.backups.check_marks()  # the marks of the import could not be saved: the file stays staged
        self._backup_import.take(token)
        entry = self.backups.add(clean, data, kept=True, imported=True)
        if device_key is not None:
            try:
                self.backup_keys.store(entry["id"], device_key)
            except ShellyError:
                self.backups.delete(entry["id"])
                raise ShellyError(KEY_NOT_STORED) from None
        name = (self.devices.get(staged["device"]) or {}).get("name")
        log.info("%s: backup of %s imported by %s", name, timetable.local_text(entry["at"], self.tz), user)
        self.events.add(
            "backup", event="imported", device=name, backup_at=entry["at"], size=entry["size"], parts=entry["parts"],
            user=user,
        )  # fmt: skip
        return self._entry_view(entry)

    def cancel_backup_import(self, token: object) -> None:
        """Discard the staged backup file (Cancel in the import dialog)."""
        if self._backup_import.get(token) is not None:
            self._backup_import.drop()
