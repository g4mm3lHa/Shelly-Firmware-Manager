"""Export and import of the firmware store and of the backups as sealed ZIP files.

An export is a normal, uncompressed ZIP (firmware files are compressed already) that
any archive tool opens. It holds one of two contents (manifest "content"):

    manifest.json        all entries plus the seal
    SHA256SUMS.txt       "<sha256>  <path>" per file, for a check without this app
    Gen2+/<type>/<type>-<version>[-upload|-import].<ext>      content "firmware"
    Gen1/<type>/<type>-v<x.y.z>[-upload|-import].<ext>        content "firmware"
    Backups/<id>.sfmb         backups of device settings      content "backups"

An export without "content" holds both (one file per store export of 3.11.0 up to
3.15.0-rc2); each import takes its own part of such a file and leaves the other.

Neither the paths nor the manifest name a device: a backup is found by its ID, and the
MAC address of its device is only inside the encrypted file, where the import reads it.
Files of earlier versions keep the backups in one folder per device
(Backups/<MAC>/<id>.sfmb); the import accepts both layouts.

The seal is an HMAC-SHA256 over the canonical JSON of the manifest (everything except
the seal itself) with a key derived from the export password (scrypt, standard
library; parameters and derivation: backup_store). Every file is listed with its
SHA-256 and size, so an import detects any change of a file or of an entry; without
the password no import is possible. The password only seals – the firmware in the
archive is not encrypted (it is public anyway). The backups of device settings are:
each file is a backup encrypted with the key of the export password (format:
backup_store), listed in the sealed manifest like a firmware file. A backup export
lists an empty firmware list ("entries"), so a version of the app that knows no
"content" imports its backups like those of a combined file.

An import reads only the files the sealed manifest names (never extracts by archive
names), checks each file of its own part against its SHA-256 and size and accepts the
manifest at the top level or in one folder (an archive that was unpacked and packed
again). The seal proves that the file is unchanged since its creator sealed it – not
who that was: the manager stores every imported file as unverified (source "import").

Pure functions without manager state; the manager (manager_transfer) decides what is
stored. All functions here block (file I/O, scrypt) and run in a worker thread.
"""

import hashlib
import hmac
import json
import re
import secrets
import struct
import time
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import backup_store
import shelly
import shelly_cloud
from changelog import MAX_TEXT
from shelly import clip

FORMAT = "shelly-firmware-manager/store-export"  # manifest "format"

FORMAT_VERSION = 1  # manifest "format_version"; other versions are refused

CONTENT_FIRMWARE = "firmware"  # manifest "content": the firmware store only

CONTENT_BACKUPS = "backups"  # manifest "content": the backups of device settings only

# Manifest "content" an import accepts; None: firmware and backups in one file (store
# exports of 3.11.0 up to 3.15.0-rc2), any other value is refused
CONTENTS = (None, CONTENT_FIRMWARE, CONTENT_BACKUPS)

# Refusals of a file that holds only the part of the other import, with the way to it
FIRMWARE_ONLY = (
    "This file holds the firmware store only – import it with “Import firmware” (Settings → Firmware & Storage)"
)
BACKUPS_ONLY = "This file holds backups only – import it with “Import backups” (Settings → Backups)"

MANIFEST = "manifest.json"

SUMS = "SHA256SUMS.txt"

# Values of an entry's "source": a manufacturer download, a user's upload, or a file the
# exporting store took over from an import itself (never verified there)
SOURCES = ("download", "upload", "import")

MAX_MANIFEST = 8 * 1024 * 1024  # bytes; upper limit for the manifest of an import

MAX_ENTRIES = 5000  # upper limit for the entries of one export

BACKUP_FOLDER = "Backups"  # folder of the backups of device settings inside an export

# Path of a backup inside an export: Backups/<ID>.sfmb as written, or Backups/<MAC>/<ID>.sfmb
# (a folder per device) in the files of earlier versions; group 1 is the ID
BACKUP_PATH_RE = re.compile(r"Backups/(?:[0-9A-F]{12}/)?([0-9a-f]{16})\.sfmb")

# Upper limit for the central directory (the list of entries) of a ZIP that is opened:
# far above an export with MAX_ENTRIES entries, far below what could exhaust memory
MAX_DIRECTORY = 2 * 1024 * 1024  # bytes

ZIP_END = b"PK\x05\x06"  # signature of the end record of a ZIP

ZIP64_LOCATOR = b"PK\x06\x07"  # signature that precedes the end record of a ZIP64 archive

ZIP64_LOCATOR_SIZE = 20  # bytes of the ZIP64 locator, which sits right before the end record

ZIP_END_SIZE = 22  # bytes of the end record without its comment (at most 65535 bytes)

# Errors of zipfile while a damaged entry is unpacked (a broken deflate stream, a cut-off entry)
UNPACK_ERRORS = (zlib.error, EOFError)

# Generated export password: 5 groups of 4 characters without easily confused ones
# (no 0/O, 1/I/L); 20 x log2(31), about 99 bit of entropy
PASSWORD_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # noqa: S105 – character set, not a password

TYPE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")  # firmware ID of an entry

# Firmware version of an entry: only the characters of Shelly's version names ("1.4.4",
# "1.5.0-beta2", Gen1 "20230913-112003/v1.14.0-gcb84623", older ones with "@"); it must also
# hold a version number (shelly.parse_version)
VERSION_TEXT_RE = re.compile(r"[A-Za-z0-9._/@+-]{1,64}")

SHA_RE = re.compile(r"[0-9a-f]{64}")

PATH_PART_RE = re.compile(r"[^A-Za-z0-9._+-]")  # characters replaced in archive names

READ_CHUNK = 1024 * 1024  # bytes per read when hashing or copying


class TransferError(ValueError):
    """An export file that cannot be imported (message is shown to the user)."""


def normalize_password(password: object) -> str:
    """Typed export password: spaces removed, upper case (the generated passwords use
    upper-case letters and digits only). Raises TransferError if missing."""
    text = re.sub(r"\s+", "", str(password or "")).upper()
    if not text or len(text) > 128:
        raise TransferError("Enter the export password")
    return text


def check_directory(path: Path) -> None:
    """Refuse a ZIP whose list of entries is larger than MAX_DIRECTORY – before
    zipfile reads that list into memory (a crafted archive can name millions of
    entries). ZIP64 archives are refused: their size fields live in another record,
    and no file handled by this app needs them. The ZIP64 locator is read from the
    20 bytes right before the end record (also when a long comment pushes it out of
    the searched tail), and an end record with ZIP64 markers is refused as well.
    Raises TransferError."""
    with path.open("rb") as handle:
        size = handle.seek(0, 2)
        tail = min(size, ZIP_END_SIZE + 65535)
        start = size - tail
        handle.seek(start)
        data = handle.read(tail)
        pos = data.rfind(ZIP_END)
        if pos < 0 or len(data) - pos < ZIP_END_SIZE:
            raise TransferError("The file is no ZIP archive")
        end = start + pos
        handle.seek(max(end - ZIP64_LOCATOR_SIZE, 0))
        before = handle.read(min(end, ZIP64_LOCATOR_SIZE))
    disk, start_disk, disk_entries, entries, directory_size, offset = struct.unpack_from("<4H2L", data, pos + 4)
    markers = 0xFFFF in (disk, start_disk, disk_entries, entries) or 0xFFFFFFFF in (directory_size, offset)
    if before.startswith(ZIP64_LOCATOR) or markers:
        raise TransferError("ZIP64 archives are not supported – pack the file as a normal ZIP")
    if directory_size > MAX_DIRECTORY:
        raise TransferError("The ZIP archive lists too many files")


def _canonical(body: dict[str, Any]) -> bytes:
    """Byte form the seal is computed over: sorted keys, no spaces, ASCII."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _seal(key: bytes, body: dict[str, Any]) -> str:
    """HMAC-SHA256 of the canonical manifest body (hex)."""
    return hmac.new(key, _canonical(body), hashlib.sha256).hexdigest()


def archive_path(meta: dict[str, Any], ext: str) -> str:
    """Readable path of a store entry inside the export (unique paths: see build)."""
    fw_type = PATH_PART_RE.sub("_", str(meta.get("type") or "unknown"))
    version = str(meta.get("version") or "unknown")
    if meta.get("gen") == 1:
        match = shelly.VERSION_RE.search(version)
        version = f"v{match.group(0)}" if match else version
        folder = "Gen1"
    else:
        folder = "Gen2+"
    source = meta.get("source")
    mark = f"-{source}" if source in SOURCES and source != "download" else ""
    return f"{folder}/{fw_type}/{fw_type}-{PATH_PART_RE.sub('_', version)}{mark}{ext}"


def _export_entry(meta: dict[str, Any], path: str) -> dict[str, Any]:
    """The manifest entry of a store entry: its path and the stored data that the
    import restores (never the file name inside the store)."""
    entry: dict[str, Any] = {
        "path": path,
        **{k: meta.get(k) for k in ("type", "gen", "version", "sha256", "size", "downloaded")},
        "source": meta["source"] if meta.get("source") in SOURCES else "download",
    }
    if entry["source"] == "upload":
        entry["sha_checked"] = bool(meta.get("sha_checked"))
    elif entry["source"] == "download":
        entry["https"] = meta.get("https") if isinstance(meta.get("https"), bool) else None
    if meta.get("intermediate") is True:
        entry["intermediate"] = True
    if isinstance(meta.get("changelog"), dict):
        entry["changelog"] = meta["changelog"]
    return entry


def _write_archive(
    target: Path,
    key: bytes,
    salt: bytes,
    app_version: str,
    content: str,
    entries: list[dict[str, Any]],
    files: Sequence[tuple[str, Path | bytes]],
    backups: Sequence[dict[str, Any]] | None = None,
) -> None:
    """Write an export: the sealed manifest (firmware entries, the list of backups when
    given), SHA256SUMS.txt and files ((archive path, source file or content) in the order
    of entries and backups)."""
    body: dict[str, Any] = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "content": content,
        "app_version": app_version,
        "exported": int(time.time()),
        "kdf": backup_store.password_header(salt),
        "entries": entries,
    }
    if backups is not None:
        body["backups"] = list(backups)
    manifest = {**body, "seal": _seal(key, body)}
    sums = "".join(f"{e['sha256']}  {e['path']}\n" for e in (*entries, *(backups or ())))
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(MANIFEST, json.dumps(manifest, indent=1, ensure_ascii=False))
        archive.writestr(SUMS, sums)
        for path, source in files:
            if isinstance(source, bytes):
                archive.writestr(path, source)
            else:
                archive.write(source, path)


def build_export(
    fw_dir: Path,
    firmware: dict[str, dict[str, Any]],
    key: bytes,
    salt: bytes,
    app_version: str,
    target: Path,
) -> dict[str, int]:
    """Write the export of the store entries (file name -> metadata) to target
    (content "firmware").

    Every file is checked against its SHA-256 first: a damaged or missing file is
    left out (counted as "damaged"), never sealed. Returns the counts {"files",
    "downloads", "uploads", "imports", "size", "damaged"}."""
    entries: list[dict[str, Any]] = []
    files: list[tuple[str, Path | bytes]] = []
    used: set[str] = set()
    damaged = 0
    order = sorted(firmware.items(), key=lambda kv: (str(kv[1].get("type")), str(kv[1].get("version")), kv[0]))
    for name, meta in order:
        source = fw_dir / name
        try:
            intact = source.is_file() and shelly_cloud.sha256_of(source) == meta.get("sha256")
        except OSError:
            intact = False
        if not intact:
            damaged += 1
            continue
        path = archive_path(meta, source.suffix.lower())
        if path in used:  # two entries with the same type/version name (e.g. upload and download)
            stem, ext = path.rsplit(".", 1)
            path = f"{stem}-{str(meta['sha256'])[:8]}.{ext}"
        used.add(path)
        entries.append(_export_entry(meta, path))
        files.append((path, source))
    _write_archive(target, key, salt, app_version, CONTENT_FIRMWARE, entries, files)
    counted = [e["source"] for e in entries]
    return {
        "files": len(entries),
        "downloads": counted.count("download"),
        "uploads": counted.count("upload"),
        "imports": counted.count("import"),
        "size": sum(int(e["size"] or 0) for e in entries),
        "damaged": damaged,
    }


def build_backup_export(
    backups: Sequence[tuple[str, bytes]], key: bytes, salt: bytes, app_version: str, target: Path
) -> dict[str, int]:
    """Write the export of the backups of device settings to target (content
    "backups", an empty firmware list). backups: (path, content), each encrypted with
    key already (see backup_store.BackupStore.sealed_copy); the path is backup_path of
    its ID. Returns {"backups", "size"}."""
    listed: list[dict[str, Any]] = [
        {"path": path, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)} for path, content in backups
    ]
    _write_archive(target, key, salt, app_version, CONTENT_BACKUPS, [], list(backups), listed)
    return {"backups": len(listed), "size": sum(len(content) for _path, content in backups)}


def backup_path(backup_id: str) -> str:
    """Path of a backup inside an export: named by its ID only, no device (BACKUP_PATH_RE)."""
    return f"{BACKUP_FOLDER}/{backup_id}{backup_store.EXTENSION}"


def generate_password() -> str:
    """A new export password in the form XXXX-XXXX-XXXX-XXXX-XXXX."""
    groups = ("".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(4)) for _ in range(5))
    return "-".join(groups)


# ------------------------------------------------------------------------------------------- Import


def _manifest_member(archive: zipfile.ZipFile) -> tuple[zipfile.ZipInfo, str]:
    """The manifest of an export: at the top level or in exactly one folder (an
    unpacked and packed again archive). Returns (member, folder prefix)."""
    found = [i for i in archive.infolist() if i.filename.rsplit("/", 1)[-1] == MANIFEST and i.filename.count("/") <= 1]
    if len(found) != 1:
        raise TransferError("No firmware store export: manifest.json missing")
    member = found[0]
    prefix = member.filename[: -len(MANIFEST)]
    return member, prefix


def _clean_changelog(value: object) -> dict[str, Any] | None:
    """A stored changelog of an entry, reduced to the known fields and limits."""
    if not isinstance(value, dict):
        return None
    date = value.get("date")
    entries = []
    items = value.get("entries")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        raw_models = item.get("models")
        models = raw_models if isinstance(raw_models, list) else []
        entries.append(
            {
                "category": clip(item.get("category"), 40) or None if item.get("category") else None,
                "text": clip(item["text"], MAX_TEXT),
                "models": sorted({clip(m, 64) for m in models if isinstance(m, str) and m})[:20],
            }
        )
        if len(entries) >= 200:
            break
    return {"date": clip(date, 32) if isinstance(date, str) else None, "entries": entries}


def _is_version(value: object) -> bool:
    """True for a text that has the form of a Shelly firmware version (VERSION_TEXT_RE)."""
    if not isinstance(value, str) or not VERSION_TEXT_RE.fullmatch(value):
        return False
    try:
        shelly.parse_version(value)
    except shelly.ShellyError:
        return False
    return True


def _clean_entry(raw: object) -> dict[str, Any]:
    """Validate one manifest entry; returns the cleaned entry or raises TransferError."""
    if not isinstance(raw, dict):
        raise TransferError("Damaged manifest: entry is not an object")
    path, sha, size = raw.get("path"), raw.get("sha256"), raw.get("size")
    ext = Path(str(path or "")).suffix.lower()
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 255
        or path.startswith("/")
        or "\\" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
        or ext not in shelly_cloud.FW_EXTENSIONS
    ):
        raise TransferError("Damaged manifest: invalid file path")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise TransferError("Damaged manifest: invalid SHA-256")
    if (
        not isinstance(size, int)
        or isinstance(size, bool)
        or not shelly_cloud.MIN_FW_SIZE <= size <= shelly_cloud.MAX_FW_SIZE
    ):
        raise TransferError("Damaged manifest: invalid file size")
    fw_type, gen, version = raw.get("type"), raw.get("gen"), raw.get("version")
    if not isinstance(fw_type, str) or not TYPE_RE.fullmatch(fw_type):
        raise TransferError("Damaged manifest: invalid firmware ID")
    if not isinstance(gen, int) or isinstance(gen, bool) or not 1 <= gen <= 9:
        raise TransferError("Damaged manifest: invalid generation")
    if not _is_version(version):
        raise TransferError("Damaged manifest: invalid version")
    downloaded = raw.get("downloaded")
    source = raw.get("source")
    if source not in SOURCES:
        raise TransferError("Damaged manifest: invalid source")
    entry: dict[str, Any] = {
        "path": path,
        "ext": ext,
        "sha256": sha,
        "size": size,
        "type": fw_type,
        "gen": gen,
        "version": version,
        "source": source,
        "downloaded": downloaded if isinstance(downloaded, int) and not isinstance(downloaded, bool) and downloaded > 0
        else None,
    }
    if source == "upload":
        entry["sha_checked"] = raw.get("sha_checked") is True
    elif source == "download":
        https = raw.get("https")
        entry["https"] = https if isinstance(https, bool) else gen != 1
    if raw.get("intermediate") is True:
        entry["intermediate"] = True
    changelog = _clean_changelog(raw.get("changelog"))
    if changelog is not None:
        entry["changelog"] = changelog
    return entry


def _clean_backup(raw: object) -> dict[str, Any]:
    """Validate the manifest entry of one backup of device settings; returns
    {"path", "id", "sha256", "size"} or raises TransferError."""
    if not isinstance(raw, dict):
        raise TransferError("Damaged manifest: entry is not an object")
    path, sha, size = raw.get("path"), raw.get("sha256"), raw.get("size")
    match = BACKUP_PATH_RE.fullmatch(path) if isinstance(path, str) else None
    if match is None:
        raise TransferError("Damaged manifest: invalid file path")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise TransferError("Damaged manifest: invalid SHA-256")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= backup_store.MAX_FILE:
        raise TransferError("Damaged manifest: invalid file size")
    return {"path": path, "id": match.group(1), "sha256": sha, "size": size}


def read_export(path: Path, password: str, part: str = CONTENT_FIRMWARE) -> dict[str, Any]:
    """Check an export for the import of one part (CONTENT_FIRMWARE or CONTENT_BACKUPS)
    completely: manifest format, seal (password) over the whole manifest, every entry and
    every file of that part (size and SHA-256). The other part of a combined export is
    neither checked nor read, only counted ("skipped"). A file of the other content, or
    one without an entry of this part, is refused. Raises TransferError with a message
    for the user.

    Returns {"exported", "app_version", "content", "prefix", "entries": [cleaned firmware
    entries], "backups": [cleaned entries of the backups], "skipped", "key"}: entries or
    backups is empty for the other part; key is the key of the export password, which
    decrypts the backups at the confirmation (kept in memory only)."""
    try:
        check_directory(path)
        with zipfile.ZipFile(path) as archive:
            member, prefix = _manifest_member(archive)
            if member.file_size > MAX_MANIFEST:
                raise TransferError("Damaged export: manifest too large")
            with archive.open(member) as handle:
                manifest = json.loads(handle.read(MAX_MANIFEST + 1)[:MAX_MANIFEST])
            if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
                raise TransferError("No firmware store export of this app")
            content = manifest.get("content")
            if manifest.get("format_version") != FORMAT_VERSION or content not in CONTENTS:
                raise TransferError("Export format not supported by this version of the app")
            salt, seal = backup_store.kdf_salt(manifest.get("kdf")), manifest.get("seal")
            if salt is None or not isinstance(seal, str):
                raise TransferError("Damaged export: seal missing")
            body = {k: v for k, v in manifest.items() if k != "seal"}
            key = backup_store.derive_key(password, salt)
            if not shelly.same_secret(seal, _seal(key, body)):
                raise TransferError("Wrong export password, or the file list was changed after the export")
            raw_entries, raw_backups = manifest.get("entries"), manifest.get("backups", [])
            if part == CONTENT_BACKUPS:
                if content == CONTENT_FIRMWARE:
                    raise TransferError(FIRMWARE_ONLY)
                entries, backups = [], _backup_entries(raw_backups)
                skipped = len(raw_entries) if isinstance(raw_entries, list) else 0
                if not backups:  # a combined file of an earlier version may hold the firmware only
                    raise TransferError(FIRMWARE_ONLY if skipped else "The file holds no backups – nothing to import")
            else:
                if content == CONTENT_BACKUPS:
                    raise TransferError(BACKUPS_ONLY)
                entries, backups = _firmware_entries(raw_entries), []
                skipped = len(raw_backups) if isinstance(raw_backups, list) else 0
                if not entries:  # a combined file of an earlier version may hold backups only
                    raise TransferError(BACKUPS_ONLY if skipped else "The file holds no firmware – nothing to import")
            for entry in (*entries, *backups):
                _check_member(archive, prefix + entry["path"], entry)
    except TransferError:
        raise
    except (
        OSError, ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError, KeyError, *UNPACK_ERRORS
    ) as err:
        raise TransferError(f"The file is no readable firmware store export ({type(err).__name__})") from None
    exported = manifest.get("exported")
    return {
        "exported": exported if isinstance(exported, int) else None,
        "app_version": clip(manifest.get("app_version"), 32),
        "content": content,
        "prefix": prefix,
        "entries": entries,
        "backups": backups,
        "skipped": skipped,
        "key": key,
    }


def _firmware_entries(raw_entries: object) -> list[dict[str, Any]]:
    """The cleaned firmware entries of a manifest (see _clean_entry); raises TransferError."""
    if not isinstance(raw_entries, list) or len(raw_entries) > MAX_ENTRIES:
        raise TransferError("Damaged manifest: file list missing")
    entries = [_clean_entry(raw) for raw in raw_entries]
    if len({e["sha256"] for e in entries}) != len(entries) or len({e["path"] for e in entries}) != len(entries):
        raise TransferError("Damaged manifest: a file is listed twice")
    return entries


def _backup_entries(raw_backups: object) -> list[dict[str, Any]]:
    """The cleaned entries of the backups of a manifest (see _clean_backup); raises TransferError."""
    if not isinstance(raw_backups, list) or len(raw_backups) > MAX_ENTRIES:
        raise TransferError("Damaged manifest: list of backups invalid")
    backups = [_clean_backup(raw) for raw in raw_backups]
    if len({b["id"] for b in backups}) != len(backups):
        raise TransferError("Damaged manifest: a file is listed twice")
    return backups


def _check_member(archive: zipfile.ZipFile, name: str, entry: dict[str, Any]) -> None:
    """The archive file of an entry exists and has the sealed size and SHA-256."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise TransferError(f"File missing in the export: {entry['path']}") from None
    if info.file_size != entry["size"]:
        raise TransferError(f"File changed since the export: {entry['path']}")
    digest, size = hashlib.sha256(), 0
    with archive.open(info) as handle:
        while chunk := handle.read(READ_CHUNK):
            size += len(chunk)
            if size > entry["size"]:
                break
            digest.update(chunk)
    if size != entry["size"] or not hmac.compare_digest(digest.hexdigest(), entry["sha256"]):
        raise TransferError(f"File changed since the export: {entry['path']}")


def extract_entry(path: Path, prefix: str, entry: dict[str, Any], target: Path) -> None:
    """Copy the file of a checked entry to target, verifying size and SHA-256 again
    (the staged export could change between check and confirmation); a file that cannot
    be unpacked any more raises TransferError as well."""
    digest, size = hashlib.sha256(), 0
    try:
        with zipfile.ZipFile(path) as archive, archive.open(prefix + entry["path"]) as src, target.open("wb") as dst:
            while chunk := src.read(READ_CHUNK):
                size += len(chunk)
                if size > entry["size"]:
                    break
                digest.update(chunk)
                dst.write(chunk)
    except UNPACK_ERRORS:
        size = -1
    if size != entry["size"] or not hmac.compare_digest(digest.hexdigest(), entry["sha256"]):
        target.unlink(missing_ok=True)
        raise TransferError(f"File changed since the check: {entry['path']}")


def read_backup(path: Path, prefix: str, entry: dict[str, Any]) -> bytes:
    """Content of the file of a checked backup entry, verifying size and SHA-256
    again (the staged export could change between check and confirmation); a file that
    cannot be unpacked any more raises TransferError as well."""
    try:
        with zipfile.ZipFile(path) as archive, archive.open(prefix + entry["path"]) as src:
            content = src.read(entry["size"] + 1)
    except UNPACK_ERRORS:
        content = b""
    if len(content) != entry["size"] or not hmac.compare_digest(hashlib.sha256(content).hexdigest(), entry["sha256"]):
        raise TransferError(f"File changed since the check: {entry['path']}")
    return content
