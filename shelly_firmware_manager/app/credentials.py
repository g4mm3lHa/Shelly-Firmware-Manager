"""Shelly passwords: per-device credentials entered in the UI (there is no shared
password option and no fallback).

Storage rules:
- Per-device passwords live only in /data/credentials.json (mode 0600), never in
  the state file, logs or API answers. Each entry is sealed (encrypted and
  authenticated) with the key of the app (backup_store.seal, the key of the backup
  store), bound to its device ID and marked with the purpose "device password"; the
  plain entries exist in memory only. The key lies in /data too: the seal protects a
  copy of this one file (shared by mistake, a support excerpt), not a reader of all of
  /data or of an unencrypted Home Assistant backup.
- Gen2+ devices: only HA1 = SHA-256("admin:<realm>:<password>") is stored with its
  realm (the device's auth domain, normally its device ID); the plain password is
  discarded right after the hash has been computed.
- Gen1 devices (Basic Auth) inevitably need the plain text, sealed like the HA1. Their
  user name is "admin" unless another one was entered: only then the entry carries it as
  "user" (entries without it sign in as "admin"). Gen2+ devices always use "admin".
- A file of plain entries (written before the entries were sealed) is read once,
  sealed and written again atomically (fsync before the rename: the old file stays
  until the new one is complete). If entries of it are dropped (another shape), a copy
  of the file as it was is kept as credentials.damaged-<time> first; without that copy
  the file is not sealed at the start.
- A file that is no JSON object is kept as credentials.damaged-<time> (never
  overwritten) and the app starts without passwords; an entry of another shape is
  dropped, one sealed with another key is kept in the file but not used. While the file
  or the key cannot be read (or the key could not be written) no password is available
  and the file is never written until the next start. Each of these is logged and
  shown as a warning (warning).

Keys of device backups (BackupKeys, only while the option "Store keys of device
backups" is on): /data/backup_keys.json (mode 0600, written like the passwords), one
entry per backup ID, each key encrypted and authenticated with the key of the backup
store (backup_store.seal) – never in the state file, logs or API answers except the
one answer of "Show key". A file that cannot be read is never written until the next
start (storing is refused), except when the option is switched off: then it is emptied.

Passwords of default configurations (DefaultConfigPasswords, only while the options
"Manage default configurations" and "Store passwords of default configurations" are on):
/data/default_config_passwords.json, stored exactly like the keys of device backups, one
entry per device ID – never in the state file, logs or any API answer (the app sends them
to their device only).
"""

import base64
import binascii
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import backup_store
import data_paths
from shelly import AUTH_USER, DeviceAuth, ShellyError, gen2_ha1, parse_json

log = logging.getLogger("sfm.credentials")

DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")  # Home Assistant device ID (key of an entry, bound into its seal)
HA1_RE = re.compile(r"^[0-9a-f]{64}$")  # a stored HA1 (hex SHA-256, see shelly.gen2_ha1)
MAX_REALM = 128  # longest realm a stored Gen2+ entry may name

# Warnings of the stored device passwords (status line) and the refusals of every change while they apply
PASSWORDS_KEY_OFF = (
    "The key of the app cannot be read or saved – the stored device passwords are not available and cannot be "
    "changed until the app is restarted. Nothing was changed in the app data."
)
PASSWORDS_UNREADABLE = (
    "The file of the device passwords cannot be read – the stored device passwords are not available and cannot "
    "be changed until the app is restarted. Nothing was changed in the app data."
)
PASSWORDS_DAMAGED = "The file of the device passwords was damaged and is kept as {name} – enter the passwords again."
PASSWORDS_OTHER_KEY = (
    "{count} stored device password(s) cannot be read with the key of this app – they stay in the app data; "
    "enter them again."
)
PASSWORDS_DROPPED = "{count} stored device password(s) were damaged and are dropped – enter them again."

MAX_PASSWORD = 128  # longer than any password a Shelly accepts
MAX_GEN1_PASSWORD = 50  # a Gen1 Shelly accepts at most 50 characters
MAX_USERNAME = 50  # longest Gen1 user name accepted here (the Gen1 API documents no limit)
# Refusal of a Gen1 user name that is empty, too long or has other than printable ASCII characters
USERNAME_INVALID = "The user name must have 1–50 characters: letters, digits and symbols without spaces or colons"
# Refusal of another user name than "admin" for a Gen2+ device
GEN2_FIXED_USER = "Gen2+ devices always use the user name “admin”"


def max_password(gen: int) -> int:
    """Longest device password a Shelly of this generation accepts."""
    return MAX_GEN1_PASSWORD if gen == 1 else MAX_PASSWORD


def validate_password(password: object, limit: int = MAX_PASSWORD) -> str:
    """The password if it is a printable string of 1 to limit characters, else ValueError."""
    if not isinstance(password, str) or not 0 < len(password) <= limit:
        raise ValueError(f"Password must have 1–{limit} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in password):
        raise ValueError("Password must not contain control characters")
    return password


def validate_username(username: object) -> str:
    """The Gen1 user name if it has 1 to MAX_USERNAME printable ASCII characters (0x21-0x7E)
    without a colon, else ValueError: Basic Auth splits user and password at the first
    colon, and how the firmware treats spaces or other characters is unknown."""
    if (
        not isinstance(username, str)
        or not 0 < len(username) <= MAX_USERNAME
        or any(not 0x21 <= ord(c) <= 0x7E or c == ":" for c in username)
    ):
        raise ValueError(USERNAME_INVALID)
    return username


def clean_entry(entry: object) -> dict[str, Any] | None:
    """A stored device password with exactly the fields store writes, None if it has
    another shape: Gen1 {"gen": 1, "password", "user" only if not "admin"} (password and
    user name as validate_password and validate_username accept them), Gen2+ {"gen": 2,
    "realm", "ha1"} (realm 1 to MAX_REALM characters without control characters, HA1 64
    lower-case hex digits)."""
    if not isinstance(entry, dict) or type(entry.get("gen")) is not int:
        return None
    try:
        if entry["gen"] == 1:
            clean: dict[str, Any] = {"gen": 1, "password": validate_password(entry.get("password"))}
            user = entry.get("user")
            if user is not None and validate_username(user) != AUTH_USER:
                clean["user"] = user
            return clean
    except ValueError:
        return None
    realm, ha1 = entry.get("realm"), entry.get("ha1")
    if (
        entry["gen"] != 2
        or not isinstance(realm, str)
        or not 0 < len(realm) <= MAX_REALM
        or any(ord(c) < 32 or ord(c) == 127 for c in realm)
        or not isinstance(ha1, str)
        or not HA1_RE.fullmatch(ha1)
    ):
        return None
    return {"gen": 2, "realm": realm, "ha1": ha1}


class Credentials:
    """Resolves the credentials to use for a device and stores device passwords (sealed
    with the key of the app, see the module text)."""

    PURPOSE = backup_store.PURPOSE_DEVICE_PASSWORD  # header "purpose" of every sealed entry

    def __init__(self, path: Path, cipher: Callable[[], bytes | None]) -> None:
        """Load the stored device passwords with the key of the app, which `cipher` returns
        (None while it cannot be read or could not be written); see the module text for a
        missing, damaged or unreadable file and for plain entries of earlier versions."""
        self.path = path
        self._cipher = cipher
        # HA device ID -> {"gen": 1, "password", optional "user"} | {"gen": 2, "realm", "ha1"};
        # user = Gen1 user name other than "admin"; realm = the auth domain the password was
        # tested against, normally the Shelly device ID. Opened entries, in memory only.
        self.entries: dict[str, dict[str, Any]] = {}
        # Sealed entries the key of the app cannot open (it was replaced): device ID -> the
        # entry as stored; written back unchanged until the device gets another password or
        # is removed, so they open again with the matching key file
        self._unopened: dict[str, str] = {}
        # Why the file must not be written in this run (None: it may); the refusal of every change
        self._refusal: str | None = None
        # Warnings of the start (damaged file, dropped entries, file or key unreadable); the
        # notes of a damaged file and dropped entries end with the next successful save
        self._notes: list[str] = []
        # Plain file whose dropped entries are not copied yet (the copy failed at the start):
        # every write copies it first, so the file is never sealed without its copy
        self._copy_pending: str | None = None
        self._load()

    def __repr__(self) -> str:
        """Never reveal secrets, not even in a debug log."""
        return f"Credentials({len(self.entries)} device password(s))"

    @property
    def warning(self) -> str | None:
        """What is wrong with the stored device passwords (status line), None if nothing.
        Never names a password, an HA1 or the key."""
        parts = list(self._notes)
        if self._unopened:
            parts.append(PASSWORDS_OTHER_KEY.format(count=len(self._unopened)))
        return " ".join(parts) or None

    @property
    def refusal(self) -> str | None:
        """Why the stored device passwords cannot be read or changed in this run (file or
        key unreadable, or the key could not be written: PASSWORDS_UNREADABLE or
        PASSWORDS_KEY_OFF), None while they can. The password dialog refuses with it before
        a device is contacted."""
        return self._refusal

    def _load(self) -> None:
        """Read the file (see __init__): open the sealed entries, check the shape of every
        entry and seal a file of plain entries once."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            text = None
        except OSError as err:  # e.g. a read error of the disk: the file is left as it is
            log.warning("Stored device passwords unreadable (%s) – not available until the next start", err)
            self._refusal = PASSWORDS_UNREADABLE
            self._notes.append(PASSWORDS_UNREADABLE)
            return
        stored: dict[str, Any] = {}
        if text is not None:
            try:
                parsed = parse_json(text, finite=True)
            except ValueError:  # also nested too deeply
                parsed = None
            if isinstance(parsed, dict):
                stored = parsed
            else:
                self._set_aside()
        key = self._cipher()
        if key is None:
            if self._refusal is None:
                self._refusal = PASSWORDS_KEY_OFF
                if stored:
                    log.warning("Key of the app not available – device passwords unavailable until the next start")
                    self._notes.append(PASSWORDS_KEY_OFF)
            return
        plain = dropped = 0
        for device_id, value in stored.items():
            entry: object = value
            if isinstance(value, str) and DEVICE_ID_RE.fullmatch(device_id):
                entry = self._opened(key, device_id, value)
                if device_id in self._unopened:
                    continue
            elif isinstance(value, dict):
                plain += 1
            clean = clean_entry(entry) if DEVICE_ID_RE.fullmatch(device_id) else None
            if clean is None:
                dropped += 1
            else:
                self.entries[device_id] = clean
        if dropped:
            log.warning("%d stored device password(s) of another shape dropped", dropped)
            self._notes.append(PASSWORDS_DROPPED.format(count=dropped))
        if self._unopened:
            log.warning("%d stored device password(s) cannot be read with the key of this app", len(self._unopened))
        if plain and self._refusal is None:
            if dropped and not self._kept_before_sealing(text or ""):
                self._copy_pending = text or ""
                return  # the plain file stays as it is; sealed at the next change after its copy
            try:
                self._write(self.entries, self._unopened)
            except OSError as err:  # the old file stays; sealed at the next change
                log.warning("Stored device passwords could not be sealed (%s) – the file stays as it was", err)
            else:
                log.info("%d stored device password(s) sealed with the key of the app", len(self.entries))

    def _kept_before_sealing(self, text: str) -> bool:
        """Keep a copy of a file of plain entries whose dropped entries the sealed file
        will no longer hold, as credentials.damaged-<time> (backup_store.keep_damaged; the
        file itself stays until the sealed one replaces it). False if the copy cannot be
        written: the file is then not sealed at the start."""
        try:
            damaged = backup_store.keep_damaged(self.path, text.encode())
        except OSError as err:
            log.warning("Stored device passwords not sealed: no copy of the file could be kept (%s)", err)
            return False
        log.warning("Stored device passwords: the file as it was is kept as %s", damaged.name)
        return True

    def _set_aside(self) -> None:
        """Keep a damaged file as credentials.damaged-<time> (never overwritten); the app
        starts without passwords. If it cannot be renamed it is left as it is and never
        written in this run."""
        try:
            damaged = backup_store.keep_damaged(self.path)
        except OSError as err:
            log.warning("Stored device passwords damaged, not renamed (%s) – unavailable until the next start", err)
            self._refusal = PASSWORDS_UNREADABLE
            self._notes.append(PASSWORDS_UNREADABLE)
            return
        log.warning("Stored device passwords damaged – kept as %s, starting without passwords", damaged.name)
        self._notes.append(PASSWORDS_DAMAGED.format(name=damaged.name))

    def _opened(self, key: bytes, device_id: str, sealed: str) -> object:
        """The entry a sealed entry holds, None if it is bound to another device ID; one the
        key cannot open is noted in _unopened (kept as stored)."""
        try:
            meta, entry = backup_store.open_sealed(
                key, base64.b64decode(sealed, validate=True), backup_store.WRONG_KEY, self.PURPOSE
            )
        except (binascii.Error, ValueError):  # also BackupError: wrong key, changed or damaged entry
            self._unopened[device_id] = sealed
            return None
        return entry if meta.get("id") == device_id else None

    def has_device_password(self, device_id: str) -> bool:
        """True if a device-specific password is stored (for the UI: set/not set)."""
        return device_id in self.entries

    def username_for(self, device_id: str) -> str:
        """Gen1 user name of the stored password of a device: its "user", else "admin"
        (also without a stored password and for entries of older versions). Not secret."""
        user = (self.entries.get(device_id) or {}).get("user")
        return user if isinstance(user, str) and user else AUTH_USER

    def auth_for(self, device_id: str, gen: int) -> DeviceAuth | None:
        """DeviceAuth for a device from its stored credentials, else None. Gen1 signs in
        with the stored user name (an entry without one: "admin")."""
        entry = self.entries.get(device_id)
        if entry and entry.get("gen") == (1 if gen == 1 else 2):
            if gen == 1:
                return DeviceAuth(gen=1, password=entry.get("password"), user=self.username_for(device_id))
            return DeviceAuth(gen=gen, ha1=entry.get("ha1"), realm=entry.get("realm"))
        return None

    @staticmethod
    def candidate(gen: int, realm: str | None, password: object, username: object = None) -> DeviceAuth:
        """DeviceAuth for a password that is about to be stored (used to test it).

        Gen1: username is the user name (validate_username; None means "admin").
        Gen2+: the user name is always "admin" (another one raises ValueError); realm is
        the realm the device's current password is bound to when an existing password is
        stored, and the device ID when a new one is set."""
        password = validate_password(password, max_password(gen))
        if gen == 1:
            user = AUTH_USER if username is None else validate_username(username)
            return DeviceAuth(gen=1, password=password, user=user)
        if username not in (None, AUTH_USER):
            raise ValueError(GEN2_FIXED_USER)
        if not realm:
            raise ValueError("Device ID unknown – run a check first")
        return DeviceAuth(gen=gen, ha1=gen2_ha1(realm, password), realm=realm)

    def store(self, device_id: str, auth: DeviceAuth, applied: bool = False) -> None:
        """Store a tested device password (Gen2+: only HA1; Gen1: the user name only when
        it is not "admin", so entries of default users stay as older versions wrote them);
        it replaces an entry the key could not open. ShellyError if it cannot be saved.
        applied=True: the device already uses this password (a confirmed change), so it is
        kept in memory even if the file cannot be written (see _save)."""
        if auth.gen == 1:
            entry: dict[str, Any] = {"gen": 1, "password": auth.password}
            if auth.user != AUTH_USER:
                entry["user"] = auth.user
        else:
            entry = {"gen": 2, "realm": auth.realm, "ha1": auth.ha1}
        unopened = {k: v for k, v in self._unopened.items() if k != device_id}
        self._save({**self.entries, device_id: entry}, unopened, applied)

    def remove(self, device_id: str, applied: bool = False) -> None:
        """Forget a device password (local only, the device is not touched), also one the
        key could not open. ShellyError if the file cannot be saved. applied=True: the
        stored password no longer works on the device (a confirmed change without storing),
        so it leaves the memory even if the file cannot be written (see _save)."""
        if device_id in self.entries or device_id in self._unopened:
            self._save(
                {k: v for k, v in self.entries.items() if k != device_id},
                {k: v for k, v in self._unopened.items() if k != device_id},
                applied,
            )

    def rename(self, old_id: str, new_id: str) -> None:
        """Move a stored password to a new HA device ID (the same Shelly was added to
        Home Assistant again and got a new ID), sealed again for that ID; nothing to do
        without one (an entry the key could not open stays where it is)."""
        entry = self.entries.get(old_id)
        if entry is not None:
            entries = {k: v for k, v in self.entries.items() if k != old_id}
            self._save({**entries, new_id: entry}, {k: v for k, v in self._unopened.items() if k != new_id})

    def _save(self, entries: dict[str, dict[str, Any]], unopened: dict[str, str], applied: bool = False) -> None:
        """Seal and write these entries (see _write), then take them over in memory: a write
        error (e.g. full disk) keeps the previous file and the previous entries and raises
        ShellyError, and so does every change while the file must not be written (_refusal).
        applied=True (the device already uses the change): a write error keeps the previous
        file but takes the entries over in memory, so the change applies until the restart."""
        if self._refusal is not None:
            log.warning("Device password not saved: the stored device passwords are not available in this run")
            raise ShellyError(self._refusal)
        try:
            self._write(entries, unopened)
        except OSError as err:
            log.error("Stored passwords could not be saved: %s", err)
            reason = err.strerror or type(err).__name__  # never the path of the file
            if applied:
                self.entries, self._unopened = entries, unopened
            raise ShellyError(f"The stored passwords could not be saved ({reason})") from None
        self.entries, self._unopened = entries, unopened
        self._notes = []  # the file is sound again

    def _write(self, entries: dict[str, dict[str, Any]], unopened: dict[str, str]) -> None:
        """Seal every entry (bound to its device ID) and write the file atomically and
        durably with mode 0600 (created with that mode, never wider; fsync before the
        rename, so a power failure cannot leave an empty file and the previous file stays
        until the new one is complete). Entries the key could not open are written as they
        were. A plain file whose copy failed at the start is copied first (_copy_pending).
        OSError if the key is not available, that copy or the file cannot be written."""
        key = self._cipher()
        if key is None:
            raise OSError("key of the app not available")
        if self._copy_pending is not None:
            damaged = backup_store.keep_damaged(self.path, self._copy_pending.encode())  # OSError: nothing written
            log.warning("Stored device passwords: the file as it was is kept as %s", damaged.name)
            self._copy_pending = None
        sealed = dict(unopened)
        for device_id, entry in entries.items():
            blob = backup_store.seal(key, {"id": device_id}, entry, purpose=self.PURPOSE)
            sealed[device_id] = base64.b64encode(blob).decode()
        data_paths.write_atomic(self.path, json.dumps(sealed).encode(), durable=True, private=True)


class BackupKeys:
    """Stored keys of device backups (see the module text): backup ID -> key, encrypted
    with the key of the backup store, which `cipher` returns (None while it cannot be read).
    The class attributes name what is stored (DefaultConfigPasswords stores other secrets
    the same way)."""

    ID_RE = backup_store.ID_RE  # the ID an entry is stored under (also bound into its seal)
    FIELD = "key"  # field of the secret inside the seal
    WHAT = "keys of the device backups"  # what the file holds (log lines and errors)
    PURPOSE = backup_store.PURPOSE_BACKUP_KEY  # header "purpose" of every sealed entry

    def __init__(self, path: Path, cipher: Callable[[], bytes | None]) -> None:
        """Load the stored entries (still encrypted); a missing file means none, an entry
        of another shape is dropped. A file that cannot be read or is no JSON object means
        none too, but it is never written in this run (store, remove and rename are refused,
        see _save); only clear (option off) empties it."""
        self.path = path
        self._cipher = cipher
        self.entries: dict[str, str] = {}  # backup ID -> sealed key (base64)
        self._unreadable = False  # the file could not be read: left as it is until clear or the next start
        try:
            data = parse_json(path.read_text(), finite=True)
            if not isinstance(data, dict):
                raise ValueError("no JSON object")
            self.entries = {k: v for k, v in data.items() if self.ID_RE.fullmatch(k) and isinstance(v, str)}
            if len(self.entries) < len(data):
                dropped = len(data) - len(self.entries)
                log.warning("%d stored entries of the %s of another shape dropped", dropped, self.WHAT)
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as err:
            log.warning(
                "File of the %s unreadable (%s) – it is left as it is, nothing is stored in it until the next start",
                self.WHAT,
                type(err).__name__,
            )
            self._unreadable = True

    def __repr__(self) -> str:
        """Never reveal secrets, not even in a debug log."""
        return f"{type(self).__name__}({len(self.entries)} entries)"

    def has(self, backup_id: str) -> bool:
        """True if a key is stored for this backup."""
        return backup_id in self.entries

    def _key(self) -> bytes:
        """The key of the backup store; ShellyError while it cannot be read."""
        key = self._cipher()
        if key is None:
            raise ShellyError(backup_store.KEY_UNREADABLE)
        return key

    def store(self, backup_id: str, key: str) -> None:
        """Store the key of a backup (encrypted); ShellyError if it cannot be saved (then it
        is not kept in memory either)."""
        sealed = backup_store.seal(self._key(), {"id": backup_id}, {self.FIELD: key}, purpose=self.PURPOSE)
        self._save({**self.entries, backup_id: base64.b64encode(sealed).decode()})

    def get(self, backup_id: str) -> str | None:
        """The stored key of a backup, None if there is none or it cannot be opened."""
        sealed = self.entries.get(backup_id)
        if sealed is None:
            return None
        try:
            meta, data = backup_store.open_sealed(
                self._key(), base64.b64decode(sealed, validate=True), backup_store.WRONG_KEY, self.PURPOSE
            )
        except (binascii.Error, ValueError, ShellyError) as err:
            log.error("Stored entry %s of the %s cannot be read: %s", backup_id, self.WHAT, type(err).__name__)
            return None
        key = data.get(self.FIELD)
        return key if meta.get("id") == backup_id and isinstance(key, str) else None

    def rename(self, old_id: str, new_id: str) -> None:
        """Move the entry of old_id to new_id, sealed again (the ID is bound into the seal);
        an entry new_id already has is kept and the old one dropped, as is an old entry that
        cannot be opened. ShellyError while the key of the backup store cannot be read (the
        entry stays) or if the file cannot be saved."""
        if old_id not in self.entries:
            return
        entries = {k: v for k, v in self.entries.items() if k != old_id}
        if new_id not in self.entries:
            key = self._key()
            secret = self.get(old_id)
            if secret is not None:
                sealed = backup_store.seal(key, {"id": new_id}, {self.FIELD: secret}, purpose=self.PURPOSE)
                entries[new_id] = base64.b64encode(sealed).decode()
        self._save(entries)

    def remove(self, *backup_ids: str) -> None:
        """Forget the keys of these backups (deleted or removed by the limit)."""
        if any(backup_id in self.entries for backup_id in backup_ids):
            self._save({k: v for k, v in self.entries.items() if k not in backup_ids})

    def clear(self) -> int:
        """Delete every stored key (option switched off; also empties a file that could not
        be read – the option asks for its deletion). Returns how many there were."""
        count = len(self.entries)
        if count or self.path.exists():
            self._save({}, clearing=True)
            self._unreadable = False
        return count

    def _save(self, entries: dict[str, str], clearing: bool = False) -> None:
        """Write these entries atomically and durably with mode 0600, then take them over in
        memory; a write error raises ShellyError and keeps the previous file and entries.
        While the file could not be read only clearing writes it (a store would replace
        what it holds): anything else raises ShellyError."""
        if self._unreadable and not clearing:
            log.warning("Stored %s not changed: their file could not be read at the start", self.WHAT)
            raise ShellyError(
                f"The file of the {self.WHAT} cannot be read – nothing is stored in it until the app is restarted"
            )
        try:
            data_paths.write_atomic(self.path, json.dumps(entries).encode(), durable=True, private=True)
        except OSError as err:
            log.error("Stored %s could not be saved: %s", self.WHAT, err)
            raise ShellyError(f"The {self.WHAT} could not be saved ({err.strerror or type(err).__name__})") from None
        self.entries = entries


class DefaultConfigPasswords(BackupKeys):
    """Stored passwords of the default configurations of the devices (see the module text):
    device ID -> password, encrypted like the keys of device backups."""

    ID_RE = DEVICE_ID_RE
    FIELD = "password"
    WHAT = "passwords of the default configurations"
    PURPOSE = backup_store.PURPOSE_DEFAULT_PASSWORD
