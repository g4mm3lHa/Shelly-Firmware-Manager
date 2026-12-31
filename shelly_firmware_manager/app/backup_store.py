"""Backups of device settings: the encrypted files below /data/backups and their list.

One file per backup, `<id>.sfmb`, plus `index.json` (what the UI lists) and `key` (the
key of this app, 32 random bytes, created at the first start; file mode 0600). A backup
belongs to a device by its MAC address, so it survives a new device ID in Home
Assistant and moves with a backup export.

An existing key file is never overwritten: one of the wrong size is renamed to
`key.damaged-<time>` before a new key is created, and one that cannot be read leaves the
backups off until the next start; so does a new key that cannot be written (e.g. a full
disk at the first start) – the app runs on without backups. At every start the tag of
every file is checked against the key, so a file the key cannot open is never listed (a schedule would
otherwise compare with a backup that cannot be restored). The check runs right after the
start in the background (verify_in_background), so the servers do not wait for it; the
first read of the list (entries, warning) or any change finishes it before it answers.

File format (all backups, also downloaded and exported ones):

    "SFMB1\\n" | header length (4 bytes, big endian) | header (JSON) | ciphertext | tag

The payload is the JSON object {"meta", "data"}, compressed with zlib and encrypted
with a key stream of SHAKE-256 over a per-file key (HMAC-SHA256 of the key and the
random nonce of the header); the tag is an HMAC-SHA256 over everything before it
(encrypt-then-MAC, standard library only). The header names the purpose of the content
("purpose": backup, backup key, default-config password or device password – the key of
this app seals all four, see credentials), so a sealed entry that names its purpose is never
opened as another kind. Entries sealed before the header named a purpose (backups, backup
keys, default-config passwords of earlier versions) are accepted as each of these three
kinds (UNMARKED_PURPOSES), never as a device password. Stored backups use the key of this app. A
downloaded or exported backup uses a key derived from its password instead (scrypt,
parameters and salt in the header) – the key of this app never leaves /data. A device
backup (kind "native") holds the archive of the device as data; it is stored the same
way, and its download is the archive itself (encrypted with the key of the device).

The key derivation (SCRYPT, SALT_BYTES, derive_key, kdf_salt) is shared with the store
export (store_transfer): the key of an export password seals its manifest (HMAC over
JSON, which starts with "{") and is the key of the backup files inside it (HMAC over
"enc"/"mac" plus nonce). The two inputs can never be equal; a future format version
would derive one named key per purpose.

A file is only decrypted after its tag was verified; the unpacked size is limited, and
nothing larger is ever sealed (it could not be opened again).
The index holds no settings, only what the lists show; a lost index is built again
from the files, a damaged one is kept as `index.damaged-<time>` first. An index that
cannot be read (disk error) is never written in that run: its marks "Kept" and
"Imported" survive for the next start, the retention removes nothing meanwhile, and a
changed mark or an import (which marks its backups) is refused (check_marks).
Backups that come from outside (import of a file or of a backup export) get their
digest computed from their content (see clean_imported).

No device or network access here (see shelly_backup and manager_backups). Scrypt blocks
for a moment: callers derive password keys in a worker thread.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import zlib
from collections import deque
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

import data_paths
import shelly_backup
from shelly import parse_json, plain

log = logging.getLogger("sfm.backups")
# Files whose tag is checked per step of the check after the start (then the event loop runs on)
VERIFY_BATCH = 32
# Error text of a file whose tag does not fit the key of this app
WRONG_KEY = "not readable with the key of this app"

MAGIC = b"SFMB1\n"  # start of every backup file

FORMAT = "shelly-firmware-manager/backup"  # header "format"

FORMAT_VERSION = 1  # header "format_version"; other versions are refused

EXTENSION = ".sfmb"  # stored, downloaded and exported backup files

INDEX = "index.json"

KEY_FILE = "key"

DAMAGED = ".damaged-"  # infix of a damaged file kept for a manual repair: <name without suffix>.damaged-<time>

# Purposes of the content sealed with the key of this app (header "purpose")
PURPOSE_BACKUP = "backup"  # a backup file (also downloaded and exported backups)
PURPOSE_BACKUP_KEY = "backup key"  # an entry of credentials.BackupKeys
PURPOSE_DEFAULT_PASSWORD = "default-config password"  # noqa: S105 – a purpose, an entry of credentials.DefaultConfigPasswords
PURPOSE_DEVICE_PASSWORD = "device password"  # noqa: S105 – a purpose, an entry of credentials.Credentials
# Purposes whose seals may carry no "purpose": backup files and the two sealed files were
# stored before the header named it (device passwords were never sealed without it)
UNMARKED_PURPOSES = frozenset({PURPOSE_BACKUP, PURPOSE_BACKUP_KEY, PURPOSE_DEFAULT_PASSWORD})

KEY_BYTES = 32

NONCE_BYTES = 16

TAG_BYTES = 32

MAX_HEADER = 4096  # bytes; upper limit for the header of a file

MAX_FILE = 4 * 1024 * 1024  # bytes; largest backup file read or accepted

MAX_PAYLOAD = 16 * 1024 * 1024  # bytes; largest unpacked payload

MAX_AHEAD_S = 86400  # seconds; an imported backup may be dated at most this far after now (clocks differ)

ID_RE = re.compile(r"^[0-9a-f]{16}$")  # ID of a backup (also checked for IDs from the URL)

MAC_RE = re.compile(r"^[0-9A-F]{12}$")  # MAC address as a backup names its device

# Why a backup was made (meta "reason"): by hand, before an update or downgrade, by a
# schedule, before another backup was restored, or "uploaded": a device backup (ZIP file
# of the device) imported from outside, whose origin cannot be checked (REASON_UPLOADED)
REASONS = ("manual", "update", "downgrade", "schedule", "restore", "uploaded")
REASON_UPLOADED = "uploaded"

# scrypt cost of a password key (backup files, store and backup exports); only exactly these values are accepted
SCRYPT = {"n": 2**15, "r": 8, "p": 1}

SCRYPT_MAXMEM = 64 * 1024 * 1024  # bytes; memory limit of the key derivation

# Key derivations at the same time in the whole app (each needs 32 MiB for about 0.1 s): further
# ones wait for their turn in their worker thread
DERIVE_PARALLEL = 2
_DERIVE_SLOTS = threading.BoundedSemaphore(DERIVE_PARALLEL)

SALT_BYTES = 16  # random salt of a password key

SALT_RE = re.compile(rf"[0-9a-f]{{{SALT_BYTES * 2}}}")  # salt as the header of a file names it

# Warning of the tab, and the error of every backup, while the key file cannot be read (or a
# new key cannot be written)
KEY_UNREADABLE = (
    "The key of the backups cannot be read or saved – backups are off until the app is restarted. "
    "Nothing was changed in the app data."
)

# Warning of the tab, and the refusal of a mark or an import, while the list of the backups cannot be read (disk error)
INDEX_UNREADABLE = (
    "The list of the backups cannot be read – the marks “Kept” and “Imported” are not shown and cannot be "
    "changed, backups cannot be imported, and no backup is removed by the limit until the app is restarted. "
    "Nothing was changed in the app data."
)

# Refusal of a backup whose content is larger than a backup file may unpack to (MAX_PAYLOAD)
TOO_LARGE = "The settings of this device are too large for a backup"

# Fields of an index entry (the meta data of the file plus size and the two markers)
ENTRY_TEXT = {"device": 64, "model": 64, "type": 64, "fw": 64, "note": 160}

# Kind of a backup (meta "kind"): the settings the app reads ("app", also every backup
# without the field) or the device's own complete backup ("native": data {"native": the
# archive as base64}, encrypted with the key of the device, see shelly_backup)
KIND_APP = "app"
KIND_NATIVE = "native"


class BackupError(ValueError):
    """A backup that cannot be read, stored or imported (message is shown to the user)."""


def normalize_mac(value: object) -> str | None:
    """MAC address in the form of the backups (12 upper-case hex digits), None if it is none."""
    text = re.sub(r"[^0-9A-Fa-f]", "", str(value or "")).upper()
    return text if MAC_RE.fullmatch(text) else None


def derive_key(password: str, salt: bytes) -> bytes:
    """Key of a password (downloaded or exported backup, store or backup export): scrypt
    with the fixed cost SCRYPT (about 0.1 s), at most DERIVE_PARALLEL at a time. Blocks:
    runs in a worker thread."""
    with _DERIVE_SLOTS:
        return hashlib.scrypt(password.encode(), salt=salt, maxmem=SCRYPT_MAXMEM, dklen=KEY_BYTES, **SCRYPT)


def password_header(salt: bytes) -> dict[str, Any]:
    """Field "kdf" of a file sealed with a password key (backup header, export manifest)."""
    return {"name": "scrypt", **SCRYPT, "salt": salt.hex()}


def kdf_salt(kdf: object) -> bytes | None:
    """Salt of a field "kdf" as password_header writes it; None if it is no such field
    or names other parameters (a weaker cost is never accepted)."""
    if not isinstance(kdf, dict) or kdf.get("name") != "scrypt" or any(kdf.get(k) != v for k, v in SCRYPT.items()):
        return None
    salt = kdf.get("salt")
    return bytes.fromhex(salt) if isinstance(salt, str) and SALT_RE.fullmatch(salt) else None


def _subkeys(key: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    """Encryption and authentication key of one file."""
    return (
        hmac.new(key, b"enc" + nonce, hashlib.sha256).digest(),
        hmac.new(key, b"mac" + nonce, hashlib.sha256).digest(),
    )


def _crypt(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    """XOR of data with the key stream of this file (the same call encrypts and decrypts)."""
    stream = hashlib.shake_256(enc_key + nonce).digest(len(data))
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big")


def seal(
    key: bytes,
    meta: dict[str, Any],
    data: dict[str, Any],
    kdf: dict[str, Any] | None = None,
    purpose: str = PURPOSE_BACKUP,
) -> bytes:
    """One backup (or another secret, see purpose) as file content, encrypted and
    authenticated with key (kdf: header field of a password key, see password_header;
    purpose: header field "purpose", checked by open_sealed). BackupError TOO_LARGE if the
    content is larger than open_sealed unpacks (MAX_PAYLOAD): it could never be opened."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    header: dict[str, Any] = {"format": FORMAT, "format_version": FORMAT_VERSION, "nonce": nonce.hex()}
    if kdf is not None:
        header["kdf"] = kdf
    header["purpose"] = purpose
    head = json.dumps(header, separators=(",", ":")).encode()
    raw = json.dumps({"meta": meta, "data": data}, separators=(",", ":")).encode()
    if len(raw) > MAX_PAYLOAD:
        raise BackupError(TOO_LARGE)
    payload = zlib.compress(raw, 6)
    enc_key, mac_key = _subkeys(key, nonce)
    body = MAGIC + len(head).to_bytes(4, "big") + head + _crypt(enc_key, nonce, payload)
    return body + hmac.new(mac_key, body, hashlib.sha256).digest()


def read_header(blob: bytes) -> tuple[dict[str, Any], int]:
    """Header of a backup file and the offset of its ciphertext; BackupError if the
    content is no backup file of this app."""
    if len(blob) > MAX_FILE:
        raise BackupError("The file is too large for a backup")
    start = len(MAGIC) + 4
    if len(blob) < start + TAG_BYTES or not blob.startswith(MAGIC):
        raise BackupError("The file is no backup of this app")
    length = int.from_bytes(blob[len(MAGIC) : start], "big")
    if not 2 <= length <= MAX_HEADER or len(blob) < start + length + TAG_BYTES:
        raise BackupError("The file is no backup of this app")
    try:
        header = json.loads(blob[start : start + length])
    except ValueError:
        raise BackupError("The file is no backup of this app") from None
    if not isinstance(header, dict) or header.get("format") != FORMAT:
        raise BackupError("The file is no backup of this app")
    if header.get("format_version") != FORMAT_VERSION:
        raise BackupError("Backup format not supported by this version of the app")
    nonce = header.get("nonce")
    if not isinstance(nonce, str) or not re.fullmatch(rf"[0-9a-f]{{{NONCE_BYTES * 2}}}", nonce):
        raise BackupError("Damaged backup file: header incomplete")
    return header, start + length


def password_salt(header: dict[str, Any]) -> bytes:
    """Salt of a file sealed with a password; BackupError if the file was not sealed
    with one (a stored file of an app) or names other parameters."""
    salt = kdf_salt(header.get("kdf"))
    if salt is None:
        raise BackupError("This file was not downloaded with a password – it cannot be imported")
    return salt


def _verified(key: bytes, blob: bytes, wrong_key: str, purpose: str = PURPOSE_BACKUP) -> tuple[bytes, bytes, int]:
    """(encryption key, nonce, offset of the ciphertext) of a backup file whose tag fits
    key and whose header names this purpose (no purpose: only one of UNMARKED_PURPOSES);
    BackupError with the text wrong_key if it does not (wrong key, changed file or content
    of another kind). Nothing is decrypted here."""
    header, offset = read_header(blob)
    nonce = bytes.fromhex(header["nonce"])
    enc_key, mac_key = _subkeys(key, nonce)
    if not hmac.compare_digest(hmac.new(mac_key, blob[:-TAG_BYTES], hashlib.sha256).digest(), blob[-TAG_BYTES:]):
        raise BackupError(wrong_key)
    named = header.get("purpose")  # covered by the tag
    if named != purpose and not (named is None and purpose in UNMARKED_PURPOSES):
        raise BackupError(wrong_key)
    return enc_key, nonce, offset


def open_sealed(
    key: bytes, blob: bytes, wrong_key: str, purpose: str = PURPOSE_BACKUP
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(meta, data) of a backup file (or of another secret, see seal) after its tag and
    purpose were verified with key; BackupError with the text wrong_key if they do not fit
    (wrong key, changed file or content of another purpose)."""
    enc_key, nonce, offset = _verified(key, blob, wrong_key, purpose)
    unpacker = zlib.decompressobj()
    try:
        raw = unpacker.decompress(_crypt(enc_key, nonce, blob[offset:-TAG_BYTES]), MAX_PAYLOAD + 1)
    except zlib.error:
        raise BackupError("Damaged backup file: content unreadable") from None
    if len(raw) > MAX_PAYLOAD or unpacker.unconsumed_tail:
        raise BackupError("Damaged backup file: content too large")
    try:
        payload = parse_json(raw)
    except ValueError:
        raise BackupError("Damaged backup file: content unreadable") from None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(meta, dict) or not isinstance(data, dict):
        raise BackupError("Damaged backup file: content incomplete")
    return meta, data


def native_data(archive: bytes) -> dict[str, Any]:
    """The data of a device backup (see KIND_NATIVE)."""
    return {"native": base64.b64encode(archive).decode()}


def native_archive(data: dict[str, Any]) -> bytes:
    """The archive of a device backup from its data; BackupError if it holds none."""
    value = data.get("native")
    try:
        archive = base64.b64decode(value if isinstance(value, str) else "", validate=True)
    except ValueError:
        archive = b""
    if not archive:
        raise BackupError("Damaged backup file: content incomplete")
    return archive


def native_digest(archive: bytes) -> str:
    """Digest of a device backup: SHA-256 of its archive."""
    return hashlib.sha256(archive).hexdigest()


def _count(value: object) -> int:
    """A count of the parts of a backup (0 for anything that is no small whole number)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10000 else 0


def clean_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """The meta data of a backup reduced to the known fields and limits (a file from
    outside can name anything); BackupError if it does not name a device and a time."""
    mac = normalize_mac(meta.get("mac"))
    at, gen = meta.get("at"), meta.get("gen")
    if mac is None or not isinstance(at, int) or isinstance(at, bool) or at <= 0:
        raise BackupError("Damaged backup file: device or time missing")
    if not isinstance(gen, int) or isinstance(gen, bool) or not 1 <= gen <= 9:
        raise BackupError("Damaged backup file: generation missing")
    backup_id = meta.get("id")
    stated = meta.get("parts")
    parts: dict[str, Any] = stated if isinstance(stated, dict) else {}
    counted = ("actions",) if gen == 1 else ("scripts", "schedules", "webhooks")
    clean: dict[str, Any] = {
        "id": backup_id if isinstance(backup_id, str) and ID_RE.fullmatch(backup_id) else secrets.token_hex(8),
        "mac": mac,
        "gen": gen,
        "at": at,
        "reason": meta.get("reason") if meta.get("reason") in REASONS else "manual",
        "kind": KIND_NATIVE if meta.get("kind") == KIND_NATIVE else KIND_APP,
        "parts": {"settings": True, **{k: _count(parts.get(k)) for k in counted}},
        "digest": meta["digest"] if isinstance(meta.get("digest"), str) and len(meta["digest"]) == 64 else None,
    }
    if gen == 1 and parts.get("partial") is True:
        clean["parts"]["partial"] = True  # the actions of the device could not be read
    for key, limit in ENTRY_TEXT.items():  # labels reach log lines and the activity log: cleaned like plain
        clean[key] = plain(meta.get(key), limit) or None if isinstance(meta.get(key), str) else None
    return clean


def clean_imported(meta: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """clean_meta for a backup from outside (an imported file or backup export): the
    digest is computed from the content, never taken from the file (a wrong one would
    let a schedule take changed settings for unchanged), a time more than
    MAX_AHEAD_S after now is refused (it would stay the newest backup for good), and so are
    a device backup larger than one read from a device (shelly_backup.NATIVE_MAX) and
    the content of an app backup that is not shaped like one (shelly_backup.well_formed)."""
    clean = clean_meta(meta)
    if clean["at"] > time.time() + MAX_AHEAD_S:
        raise BackupError("Damaged backup file: its time lies in the future")
    if clean["kind"] == KIND_NATIVE:
        archive = native_archive(data)
        if len(archive) > shelly_backup.NATIVE_MAX:
            raise BackupError(shelly_backup.NATIVE_TOO_LARGE)
        if shelly_backup.native_refused(archive, f"{clean.get('device') or '?'}: import"):
            raise BackupError(shelly_backup.NATIVE_PLAIN)
        clean["digest"] = native_digest(archive)
        return clean
    if not shelly_backup.well_formed(clean["gen"], data):  # the comparison and the restore rely on the shape
        raise BackupError("Damaged backup file: content incomplete")
    try:
        clean["digest"] = shelly_backup.digest(clean["gen"], data)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        raise BackupError("Damaged backup file: content incomplete") from None
    return clean


def keep_damaged(path: Path, content: bytes | None = None) -> Path:
    """Rename a damaged file to <name without suffix>.damaged-<time> next to it (a random
    ending if that name is taken: an earlier one is never overwritten) and return the new
    path; OSError if it cannot be renamed. content (the file as it was read): the file
    stays and a copy of it is written under that name instead (durably, mode 0600), for a
    file that is about to be replaced; OSError if the copy cannot be written."""
    damaged = path.with_name(path.stem + DAMAGED + time.strftime("%Y%m%d-%H%M%S"))
    if damaged.exists():
        damaged = damaged.with_name(f"{damaged.name}-{secrets.token_hex(3)}")
    if content is None:
        path.rename(damaged)
    else:
        temp = damaged.with_name(damaged.name + ".tmp")
        data_paths.write_atomic(damaged, content, temp, durable=True, private=True)
    return damaged


class BackupStore:
    """The stored backups: files, key and index. Entries are plain JSON objects
    {"id", "mac", "gen", "at", "reason", "kind", "note", "device", "model", "type", "fw",
    "parts", "digest", "size", "kept", "imported"}."""

    def __init__(self, folder: Path) -> None:
        """Load the key (created at the first start) and the index; a missing or
        damaged index is built again from the files."""
        self.folder = folder
        self._entries: list[dict[str, Any]] = []  # listed backups, newest first (read: entries)
        # Set if the files could not be read with the key of this app (key lost): shown in the tab
        self._warning: str | None = None
        # Listed files whose tag is not checked yet (the check after the start) and the
        # number of files that could not be read so far (for the warning)
        self._pending: deque[str] = deque()
        self._unreadable = 0
        self.rev = 0  # grows with every change of the list (the UI reloads the tab)
        # Index rows of files the key cannot open: not listed, but kept in the index, so
        # with the matching key file they come back with their marks (a "Kept" backup
        # must not become one the retention removes)
        self._hidden: list[dict[str, Any]] = []
        # Set if index.json could not be read at the start (disk error): it is not written in
        # this run, marks cannot be changed and the retention removes nothing (the marks are unknown)
        self._index_unread = False
        folder.mkdir(parents=True, exist_ok=True)
        for path in folder.glob(".part-*"):  # left behind by a crash while a file was written
            path.unlink(missing_ok=True)
        self.key = self._load_key()  # None: the key file cannot be read, backups are off (warning set)
        if self.key is not None:
            self._load()

    # ------------------------------------------------------------------------------------------ Storage

    def _load_key(self) -> bytes | None:
        """The key of this app; created (and synced to the disk) if there is none.

        An existing key file is never overwritten: one of the wrong size is renamed to
        key.damaged-<time> first (keep_damaged). If the file cannot be read (any error but a missing
        file, e.g. a short read error of the disk) no new key is made: returns None and
        sets the warning, the backups stay off until the next start. So does a new key
        that cannot be written (e.g. a full disk): the app runs on without backups and
        sealed passwords."""
        path = self.folder / KEY_FILE
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            if any(self.folder.glob("*" + EXTENSION)):
                log.error("Backup key missing – stored backups cannot be read, a new key is used")
        except OSError as err:
            log.error("Backup key unreadable (%s) – backups are off until the next start", err)
            self._warning = KEY_UNREADABLE
            return None
        else:
            if len(key) == KEY_BYTES:
                return key
            try:
                damaged = keep_damaged(path)
            except OSError as err:
                log.error("Backup key has the wrong size and cannot be renamed (%s) – backups are off", err)
                self._warning = KEY_UNREADABLE
                return None
            log.error(
                "Backup key has the wrong size – kept as %s, stored backups cannot be read, a new key is used",
                damaged.name,
            )
        key = secrets.token_bytes(KEY_BYTES)
        try:
            self._write(path, key)
        except OSError as err:  # never stops the app: backups stay off until the next start
            log.error("Backup key could not be saved (%s) – backups are off until the next start", err)
            self._warning = KEY_UNREADABLE
            return None
        return key

    def _key(self) -> bytes:
        """The key of this app; BackupError while it cannot be read (backups are off)."""
        if self.key is None:
            raise BackupError(KEY_UNREADABLE)
        return self.key

    @staticmethod
    def _write(path: Path, content: bytes) -> None:
        """Write a file atomically and durably, mode 0600; the temporary name .part-<random>
        is removed at the start if a crash left it behind."""
        temp = path.with_name(f".part-{secrets.token_hex(6)}")
        data_paths.write_atomic(path, content, temp, durable=True, private=True)

    def _path(self, backup_id: str) -> Path:
        """File of a backup (the ID is checked: never a path from outside)."""
        if not ID_RE.fullmatch(backup_id):
            raise BackupError("Unknown backup")
        return self.folder / f"{backup_id}{EXTENSION}"

    @property
    def entries(self) -> list[dict[str, Any]]:
        """The listed backups, newest first; finishes the check of the files first."""
        self.verify_pending()
        return self._entries

    @property
    def warning(self) -> str | None:
        """Why backups are not listed or are off (shown in the tab); finishes the check first."""
        self.verify_pending()
        return self._warning

    def _load(self) -> None:
        """Read the index; entries without a file are dropped, files without an entry
        (or all files, if the index is unreadable) are read and opened now. The tag of
        every listed file is checked against the key afterwards (verify_pending, nothing
        is decrypted): a file it does not fit, or a listed file that cannot be read, is
        then taken off the list, counted in the warning and keeps its row (_hidden). An
        index that is no JSON or no list of backups (also one nested too deeply, see
        parse_json) is damaged: kept as index.damaged-<time>, then built again from the
        files. An index that cannot be read (disk error) is left as it is for this run
        (_index_unread): the list is built from the files without the marks."""
        listed: dict[str, dict[str, Any]] = {}
        path = self.folder / INDEX
        try:
            stored = parse_json(path.read_text(), finite=True)
            rows = stored.get("backups") if isinstance(stored, dict) else None
            if not isinstance(rows, list):
                raise ValueError("no list of backups")
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("id"), str) and ID_RE.fullmatch(row["id"]):
                    listed[row["id"]] = row
        except FileNotFoundError:
            pass
        except ValueError as err:
            try:
                damaged = keep_damaged(path)
            except OSError as rename_error:  # left as it is, like an index that cannot be read
                log.error("Backup list damaged, not renamed (%s) – left untouched until the next start", rename_error)
                self._index_unread = True
            else:
                log.error("Backup list damaged (%s) – kept as %s, reading the files again", err, damaged.name)
        except OSError as err:
            log.error("Backup list unreadable (%s) – reading the files, left untouched until the next start", err)
            self._index_unread = True
        files = {
            path.stem: path
            for path in sorted(self.folder.glob("*" + EXTENSION))
            if ID_RE.fullmatch(path.stem) and not path.is_symlink() and path.is_file()
        }
        kept: list[dict[str, Any]] = []
        found: list[dict[str, Any]] = []
        key = self._key()
        for backup_id, path in files.items():
            row = listed.get(backup_id)
            try:
                if row is None:
                    blob = path.read_bytes()
                    meta, _data = open_sealed(key, blob, WRONG_KEY)
                    row = {**clean_meta({**meta, "id": backup_id}), "kept": False, "imported": False}
                    log.warning("Backup %s was not listed – read again from its file", backup_id)
                    found.append(self._entry({**row, "size": len(blob)}))
                    continue
                try:
                    size = path.stat().st_size
                except OSError:  # a read error (disk) keeps the row and its marks, as a wrong key does
                    self._hidden.append(self._entry(row))
                    raise
                kept.append(self._entry({**row, "size": size}))
                self._pending.append(backup_id)  # its tag is checked after the start
            except (OSError, BackupError) as err:
                self._unreadable += 1
                log.error("Backup file %s unreadable: %s", path.name, err)
        self._set_warning()
        # The listed backups keep their order (newest first, the one stored last first
        # within a second); the stable sort only repairs a list that is out of order
        order = {backup_id: place for place, backup_id in enumerate(listed)}
        kept.sort(key=lambda e: order[e["id"]])
        self._entries = sorted(kept, key=lambda e: -e["at"])
        for entry in found:
            self._insert(entry)
        if [e["id"] for e in self._entries + self._hidden] != list(listed):  # files were added or are gone
            self._save()

    def _set_warning(self) -> None:
        """Warning of the tab while files cannot be read with the key of this app or the list
        could not be read at the start."""
        parts = [INDEX_UNREADABLE] if self._index_unread else []
        if self._unreadable:
            parts.append(
                f"{self._unreadable} backup file(s) cannot be read with the key of this app and are not listed. "
                "The files are kept in the app data."
            )
        if parts:
            self._warning = " ".join(parts)

    def verify_pending(self, limit: int | None = None) -> None:
        """Check the tag of listed files that are not checked yet (at most `limit`, all
        if None): a file the key does not fit, or one that cannot be read, is taken off
        the list, keeps its row (_hidden) and is counted in the warning."""
        failed = False
        checked = 0
        while self._pending and (limit is None or checked < limit):
            backup_id = self._pending.popleft()
            checked += 1
            entry = next((e for e in self._entries if e["id"] == backup_id), None)
            if entry is None or self.key is None:  # deleted meanwhile
                continue
            try:
                _verified(self.key, self._path(backup_id).read_bytes(), WRONG_KEY)
            except (OSError, BackupError) as err:
                log.error("Backup file %s unreadable: %s", f"{backup_id}{EXTENSION}", err)
                self._entries.remove(entry)
                self._hidden.append(entry)
                self._unreadable += 1
                failed = True
        if failed:
            self._set_warning()
            self._save()  # also a new list revision: the tab is read again

    async def verify_in_background(self) -> None:
        """Check the files of the list after the start, VERIFY_BATCH at a time, so that the
        event loop (UI, download server) keeps running in between."""
        while self._pending:
            self.verify_pending(VERIFY_BATCH)
            await asyncio.sleep(0)

    def _insert(self, entry: dict[str, Any]) -> None:
        """Put an entry at its place in the list: newest first, and before the
        entries of the same second (the one stored last is the newest). A hidden row
        of the same ID goes: its file was just replaced by a readable one (import)."""
        self._hidden = [row for row in self._hidden if row["id"] != entry["id"]]
        place = next((i for i, e in enumerate(self._entries) if e["at"] <= entry["at"]), len(self._entries))
        self._entries.insert(place, entry)

    @staticmethod
    def _entry(row: dict[str, Any]) -> dict[str, Any]:
        """Index entry with exactly the known fields."""
        clean = clean_meta(row)
        size = row.get("size")
        return {
            **clean,
            "size": size if isinstance(size, int) and not isinstance(size, bool) else 0,
            "kept": row.get("kept") is True,
            "imported": row.get("imported") is True,
        }

    def _save(self) -> None:
        """Write the index; a write error is logged (the files themselves stay complete
        and are read again at the next start). An index that could not be read at the
        start is never replaced in this run (its marks would be lost): the files are
        reconciled with it at the next start."""
        self.rev += 1
        if self._index_unread:
            return
        try:
            rows = self._entries + self._hidden
            self._write(self.folder / INDEX, json.dumps({"backups": rows}, separators=(",", ":")).encode())
        except OSError as err:
            log.error("Backup list could not be written: %s", err)

    # ------------------------------------------------------------------------------------------- Access

    def of(self, mac: object) -> list[dict[str, Any]]:
        """Backups of the device with this MAC address, newest first."""
        wanted = normalize_mac(mac)
        return [e for e in self.entries if e["mac"] == wanted] if wanted else []

    def get(self, backup_id: object) -> dict[str, Any] | None:
        """Index entry of a backup, None if there is none."""
        return next((e for e in self.entries if e["id"] == backup_id), None)

    def totals(self) -> dict[str, int]:
        """Number of backups, of devices that have one and the size of all files."""
        return {
            "count": len(self.entries),
            "devices": len({e["mac"] for e in self.entries}),
            "size": sum(e["size"] for e in self.entries),
        }

    def _store_file(self, clean: dict[str, Any], data: dict[str, Any], kept: bool, imported: bool) -> dict[str, Any]:
        """Encrypt and write the file of one backup (clean: see clean_meta); returns its
        index entry, not listed yet. Changes nothing of the store itself, so it may run
        in a worker thread; BackupError if the file cannot be written or could not be
        opened again (larger than MAX_FILE, or its content than MAX_PAYLOAD: see seal)."""
        blob = seal(self._key(), clean, data)
        if len(blob) > MAX_FILE:
            raise BackupError(TOO_LARGE)
        try:
            self._write(self._path(clean["id"]), blob)
        except OSError as err:
            # the answer names the reason only, the path of the file goes to the log
            log.error("Backup file could not be written: %s", err)
            raise BackupError(f"The backup could not be written: {err.strerror or type(err).__name__}") from None
        return {**clean, "size": len(blob), "kept": kept, "imported": imported}

    def add(
        self, meta: dict[str, Any], data: dict[str, Any], kept: bool = False, imported: bool = False
    ) -> dict[str, Any]:
        """Store a backup (encrypted with the key of this app) and list it. Returns its
        index entry; BackupError if the file cannot be written, and INDEX_UNREADABLE for a
        backup with a mark while the list could not be read (see check_marks)."""
        if kept or imported:
            self.check_marks()
        clean = clean_meta(meta)
        if self.get(clean["id"]) is not None:
            raise BackupError("This backup is stored already")
        entry = self._store_file(clean, data, kept, imported)
        self._insert(entry)
        self._save()
        return entry

    def write_many(self, items: Sequence[tuple[dict[str, Any], dict[str, Any], bool]]) -> list[dict[str, Any]]:
        """First half of storing many backups at once (backup import): encrypt and write
        the file of each (meta, data, kept), marked as imported. Blocking, for a worker
        thread: the list is neither read nor changed here. A file that cannot be
        written is skipped (logged). Returns the entries for list_many. BackupError
        INDEX_UNREADABLE before any file is written while the list could not be read
        (check_marks: every imported backup carries a mark)."""
        self.check_marks()
        written = []
        for meta, data, kept in items:
            try:
                written.append(self._store_file(clean_meta(meta), data, kept, True))
            except BackupError as err:
                log.error("Imported backup %s not stored: %s", meta.get("id"), err)
        return written

    def list_many(self, entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Second half: list the entries of write_many and write the index once. An entry
        whose ID is listed by now is skipped. Returns the listed entries."""
        listed = [entry for entry in entries if self.get(entry["id"]) is None]
        for entry in listed:
            self._insert(entry)
        if listed:
            self._save()
        return listed

    def _open(self, backup_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """(meta, data) of the file of a backup, without a look at the list (safe in a
        worker thread); BackupError if it is gone or unreadable."""
        try:
            blob = self._path(backup_id).read_bytes()
        except OSError as err:
            # the answer names the reason only, the path of the file goes to the log
            log.error("Backup file cannot be read: %s", err)
            raise BackupError(f"The backup file cannot be read: {err.strerror or type(err).__name__}") from None
        return open_sealed(self._key(), blob, "The backup cannot be read with the key of this app")

    def load(self, backup_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """(meta, data) of a stored backup; BackupError if it is gone or unreadable."""
        if self.get(backup_id) is None:
            raise BackupError("Unknown backup")
        return self._open(backup_id)

    def delete(self, backup_id: str) -> dict[str, Any]:
        """Delete a backup and its file. Returns the removed entry."""
        entry = self.get(backup_id)
        if entry is None:
            raise BackupError("Unknown backup")
        with contextlib.suppress(OSError):
            self._path(backup_id).unlink(missing_ok=True)
        self.entries.remove(entry)
        self._save()
        return entry

    def check_marks(self) -> None:
        """BackupError INDEX_UNREADABLE while the list could not be read at the start: it is
        not written in this run, so a mark ("Kept", "Imported") set now – a changed mark or
        an imported backup – would be lost at the next start, when the list is built from the
        files. A new backup without a mark is stored as usual."""
        if self._index_unread:
            raise BackupError(INDEX_UNREADABLE)

    def set_kept(self, backup_id: str, kept: bool) -> dict[str, Any]:
        """Mark a backup as kept (never removed automatically) or take the mark off;
        BackupError INDEX_UNREADABLE while the list could not be read (the mark could not be saved)."""
        entry = self.get(backup_id)
        if entry is None:
            raise BackupError("Unknown backup")
        self.check_marks()
        entry["kept"] = kept
        self._save()
        return entry

    def prune(self, mac: object, keep: int, spare: Collection[str] = ()) -> list[dict[str, Any]]:
        """Apply the retention to one device: of its backups that are not marked as
        kept only the newest `keep` stay. The backups with an ID in `spare` (the one just
        stored, the one being restored) still count but are not removed now; the next
        backup of the device applies the rule to them. Returns the removed entries
        (oldest last). Nothing is removed while the list could not be read at the start:
        the marks "Kept" are unknown then."""
        if self._index_unread:
            log.info("Backup list unreadable – the limit of backups per device is applied after the next start")
            return []
        counted = [e for e in self.of(mac) if not e["kept"]]
        removed = [e for e in counted[max(keep, 1) :] if e["id"] not in spare]
        for entry in removed:
            with contextlib.suppress(OSError):
                self._path(entry["id"]).unlink(missing_ok=True)
            self.entries.remove(entry)
        if removed:
            self._save()
        return removed

    def sealed_copy(self, entry: dict[str, Any], key: bytes, salt: bytes) -> bytes:
        """A stored backup (its index entry, or a copy of it) as file content sealed with
        a password key (download and backup export); the key of this app is not part of
        it. The list is not read here: safe in a worker thread."""
        meta, data = self._open(entry["id"])
        # "kept" travels with the file (a backup import takes it over); "imported" is set by the importing app
        clean = {**clean_meta({**meta, "id": entry["id"]}), "exported": int(time.time()), "kept": entry["kept"] is True}
        return seal(key, clean, data, password_header(salt))

    def known(self, meta: dict[str, Any]) -> bool:
        """True if this backup is stored already: same ID, or the same device, time and content."""
        return any(
            e["id"] == meta.get("id")
            or (e["mac"], e["at"], e["digest"]) == (meta.get("mac"), meta.get("at"), meta.get("digest"))
            for e in self.entries
        )
