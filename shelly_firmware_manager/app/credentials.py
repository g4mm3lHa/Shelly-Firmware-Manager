"""Shelly passwords: per-device credentials entered in the UI (there is no shared
password option and no fallback).

Storage rules:
- Per-device passwords live only in /data/credentials.json (mode 0600), never in
  the state file, logs or API answers.
- Gen2+ devices: only HA1 = SHA-256("admin:<realm>:<password>") is stored with its
  realm (the device's auth domain, normally its device ID); the plain password is
  discarded right after the hash has been computed.
- Gen1 devices (Basic Auth) inevitably need the plain text; the file is part of
  Home Assistant backups (see README). Their user name is "admin" unless another one
  was entered: only then the entry carries it as "user" (entries without it sign in
  as "admin"). Gen2+ devices always use "admin".

Keys of device backups (BackupKeys, only while the option "Store keys of device
backups" is on): /data/backup_keys.json (mode 0600, written like the passwords), one
entry per backup ID, each key encrypted and authenticated with the key of the backup
store (backup_store.seal) – never in the state file, logs or API answers except the
one answer of "Show key".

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


class Credentials:
    """Resolves the credentials to use for a device and stores device passwords."""

    def __init__(self, path: Path) -> None:
        """Load stored device passwords; a missing or broken file means none."""
        self.path = path
        # HA device ID -> {"gen": 1, "password", optional "user"} | {"gen": 2, "realm", "ha1"};
        # user = Gen1 user name other than "admin"; realm = the auth domain the password was
        # tested against, normally the Shelly device ID
        self.entries: dict[str, dict[str, Any]] = {}
        try:
            data = parse_json(path.read_text(), finite=True)
            if isinstance(data, dict):
                self.entries = {k: v for k, v in data.items() if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as err:
            log.warning("Credentials file unreadable, ignoring it: %s", type(err).__name__)

    def __repr__(self) -> str:
        """Never reveal secrets, not even in a debug log."""
        return f"Credentials({len(self.entries)} device password(s))"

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

    def store(self, device_id: str, auth: DeviceAuth) -> None:
        """Store a tested device password (Gen2+: only HA1; Gen1: the user name only when
        it is not "admin", so entries of default users stay as older versions wrote them)."""
        if auth.gen == 1:
            entry: dict[str, Any] = {"gen": 1, "password": auth.password}
            if auth.user != AUTH_USER:
                entry["user"] = auth.user
            self.entries[device_id] = entry
        else:
            self.entries[device_id] = {"gen": 2, "realm": auth.realm, "ha1": auth.ha1}
        self._save()

    def remove(self, device_id: str) -> None:
        """Forget a device password (local only, the device is not touched)."""
        if self.entries.pop(device_id, None) is not None:
            self._save()

    def rename(self, old_id: str, new_id: str) -> None:
        """Move a stored password to a new HA device ID (the same Shelly was added to
        Home Assistant again and got a new ID); nothing to do without one."""
        entry = self.entries.pop(old_id, None)
        if entry is not None:
            self.entries[new_id] = entry
            self._save()

    def _save(self) -> None:
        """Write atomically and durably with mode 0600 (created with that mode, never
        wider; fsync before the rename, so a power failure cannot leave an empty file).

        A write error (e.g. full disk) keeps the previous file and raises ShellyError;
        the entries in memory stay as changed until the app restarts."""
        try:
            data_paths.write_atomic(self.path, json.dumps(self.entries).encode(), durable=True, private=True)
        except OSError as err:
            log.error("Stored passwords could not be saved: %s", err)
            raise ShellyError(f"The stored passwords could not be saved ({err})") from None


class BackupKeys:
    """Stored keys of device backups (see the module text): backup ID -> key, encrypted
    with the key of the backup store, which `cipher` returns (None while it cannot be read).
    The class attributes name what is stored (DefaultConfigPasswords stores other secrets
    the same way)."""

    ID_RE = backup_store.ID_RE  # the ID an entry is stored under (also bound into its seal)
    FIELD = "key"  # field of the secret inside the seal
    WHAT = "keys of the device backups"  # what the file holds (log lines and errors)

    def __init__(self, path: Path, cipher: Callable[[], bytes | None]) -> None:
        """Load the stored entries (still encrypted); a missing or broken file means none."""
        self.path = path
        self._cipher = cipher
        self.entries: dict[str, str] = {}  # backup ID -> sealed key (base64)
        try:
            data = parse_json(path.read_text(), finite=True)
            if isinstance(data, dict):
                self.entries = {
                    k: v for k, v in data.items() if self.ID_RE.fullmatch(k) and isinstance(v, str)
                }
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as err:
            log.warning("File of the %s unreadable, ignoring it: %s", self.WHAT, type(err).__name__)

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
        """Store the key of a backup (encrypted); ShellyError if it cannot be saved."""
        sealed = backup_store.seal(self._key(), {"id": backup_id}, {self.FIELD: key})
        self.entries[backup_id] = base64.b64encode(sealed).decode()
        self._save()

    def get(self, backup_id: str) -> str | None:
        """The stored key of a backup, None if there is none or it cannot be opened."""
        sealed = self.entries.get(backup_id)
        if sealed is None:
            return None
        try:
            meta, data = backup_store.open_sealed(
                self._key(), base64.b64decode(sealed, validate=True), backup_store.WRONG_KEY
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
        if new_id not in self.entries:
            key = self._key()
            secret = self.get(old_id)
            if secret is not None:
                sealed = backup_store.seal(key, {"id": new_id}, {self.FIELD: secret})
                self.entries[new_id] = base64.b64encode(sealed).decode()
        del self.entries[old_id]
        self._save()

    def remove(self, *backup_ids: str) -> None:
        """Forget the keys of these backups (deleted or removed by the limit)."""
        if any(self.entries.pop(backup_id, None) is not None for backup_id in list(backup_ids)):
            self._save()

    def clear(self) -> int:
        """Delete every stored key (option switched off). Returns how many there were."""
        count = len(self.entries)
        if count or self.path.exists():
            self.entries = {}
            self._save()
        return count

    def _save(self) -> None:
        """Write atomically and durably with mode 0600; a write error raises ShellyError."""
        try:
            data_paths.write_atomic(self.path, json.dumps(self.entries).encode(), durable=True, private=True)
        except OSError as err:
            log.error("Stored %s could not be saved: %s", self.WHAT, err)
            raise ShellyError(f"The {self.WHAT} could not be saved ({err})") from None


class DefaultConfigPasswords(BackupKeys):
    """Stored passwords of the default configurations of the devices (see the module text):
    device ID -> password, encrypted like the keys of device backups."""

    ID_RE = re.compile(r"^[0-9a-f]{32}$")  # Home Assistant device ID
    FIELD = "password"
    WHAT = "passwords of the default configurations"
