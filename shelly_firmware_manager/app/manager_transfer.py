"""Manager, layer 3 of 9: files into and out of the stores – manual uploads and the
export/import of the firmware store and of the backups, received in parts.

Files arrive in parts of at most PART_MAX (Home Assistant Ingress refuses request bodies
above 16 MiB); one incomplete transfer per kind is kept (_receiving) and dropped after
PART_TTL_S without a part. A manual upload is first staged (temporary name below the
firmware folder, removed at start like an incomplete download), then confirmed with
type and version; only one upload is staged at a time.

The firmware store and the backups of device settings are each exported as one sealed
ZIP file and imported on another instance (format and checks: store_transfer); the
backups travel encrypted with the key of the export password. Each export has its own
password, generated here and shown once, and its own token, valid until
manager_core.DOWNLOAD_GRACE_S after the file was sent completely once (at most
manager_core.DOWNLOAD_REQUESTS requests); each import
its own staged file (temporary file, PART_PREFIX), checked completely and stored only
after the user confirmed the summary. Both imports share one lock (_import_lock) and
the storing block (_import_storing). A combined file of earlier versions (firmware and
backups) goes through both imports, each taking its own part. A fresh installation
asks whether to import before its first check (first_start_open, see ManagerCore).
"""

import asyncio
import hmac
import logging
import re
import secrets
import time
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import backup_store
import data_paths
import shelly
import shelly_cloud
import store_transfer
from manager_core import (
    PART_PREFIX,
    SOURCE_DOWNLOAD,
    SOURCE_IMPORT,
    SOURCE_UPLOAD,
    FirmwareMeta,
    Pending,
    first_request,
)
from manager_store import STABLE_VERSION_RE, FirmwareStore
from shelly import ShellyError, clip

log = logging.getLogger("sfm.manager")

# Manual firmware upload: the file is first staged (temporary name below
# FW_DIR, removed at start like an incomplete download), then confirmed with type
# and version. Only one upload is staged at a time.
UPLOAD_PREFIX = PART_PREFIX + "upload-"

UPLOAD_TTL_S = 900  # a staged upload that is not confirmed within 15 min is dropped

# Files arrive in parts: Home Assistant Ingress refuses request bodies above 16 MiB, so
# the UI sends larger files as consecutive parts (offset, total size, transfer ID).
# A transfer that receives no part for PART_TTL_S is dropped.
PART_MAX = 8 * 1024 * 1024  # largest part per request (bytes); the UI sends exactly this

PART_TTL_S = 300  # seconds without a part before an incomplete transfer is dropped

TRANSFER_ID_RE = re.compile(r"^[0-9a-f]{32}$")  # ID of a transfer in parts

# Gen2+ beta versions as Shelly names them ("1.5.0-beta2", also release candidates):
# accepted for an upload only while the option beta_firmware is on
BETA_VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}-(beta|rc)\d{1,3}$")

EXPORT_PREFIX = PART_PREFIX + "export-"  # temporary export file (removed at start)

IMPORT_PREFIX = PART_PREFIX + "import-"  # staged store import (removed at start)

BACKUP_IMPORT_PREFIX = PART_PREFIX + "backup-store-import-"  # staged backup import (removed at start)

BACKUP_STORE_IMPORT = "backup-store-import"  # kind of the transfer in parts of a backup import

EXPORT_TTL_S = 600  # a prepared export must be downloaded within 10 min
# Refusal of the download of an unknown, expired or used export (sent completely more than
# manager_core.DOWNLOAD_GRACE_S before, or its requests used up: manager_core.DOWNLOAD_REQUESTS)
# (also its status, see web_base.DownloadStatus)
EXPORT_EXPIRED = "Export expired – please start it again"
# Refusal of an export without the free disk space for it (step 1, and step 2 again: also its status)
EXPORT_NO_SPACE = "Not enough free disk space for the export"

IMPORT_TTL_S = 900  # a staged import that is not confirmed within 15 min is dropped

SPACE_MARGIN = 20 * 1024 * 1024  # bytes kept free besides an export or import


class Transfers(FirmwareStore):
    """Files into and out of the stores: uploads, export and import of the firmware store
    and of the backups (in parts)."""

    # --------------------------------------------------------------------------------------- Transfers in parts

    def _drop_receiving(self, kind: str) -> None:
        """Forget an incomplete transfer of this kind and remove its temporary file."""
        part = self._receiving.pop(kind, None)
        if part:
            self._stop_idle_timer(part)
            part["path"].unlink(missing_ok=True)

    @staticmethod
    def _stop_idle_timer(part: dict[str, Any]) -> None:
        """No longer drop this transfer by itself (a part arrives, or it ended)."""
        timer = part.pop("timer", None)
        if timer is not None:
            timer.cancel()

    def _drop_idle(self, kind: str, part: dict[str, Any]) -> None:
        """Timer: no further part arrived for PART_TTL_S, so the transfer is given up and its
        temporary file no longer takes space."""
        if self._receiving.get(kind) is part:
            log.info("Incomplete file transfer (%s) dropped: no further part arrived", kind)
            self._drop_receiving(kind)

    async def _receive_part(
        self,
        kind: str,
        prefix: str,
        chunks: AsyncIterator[bytes],
        length: int,
        total: int,
        offset: int,
        transfer: object,
        space: int = 0,
    ) -> dict[str, Any] | None:
        """Append one part of a file transfer (kind "upload", "import" or
        BACKUP_STORE_IMPORT) to its temporary file. The first part (offset 0, no
        transfer ID) starts a new transfer and replaces an incomplete one of the same
        kind; every further part must name the transfer and continue exactly at the
        received size. A transfer without a further part for PART_TTL_S is dropped with its
        file (_drop_idle). space: free bytes the transfer needs (checked at the start).

        Returns None while parts are missing, else {"path", "size"} of the complete
        file (no longer tracked here). Raises ValueError for invalid parts and
        ShellyError for an unknown or expired transfer; the transfer is dropped on
        any error inside a part."""
        if not 0 < length <= PART_MAX or offset < 0 or offset + length > total:
            self._drop_receiving(kind)
            raise ValueError("Invalid part of the file transfer")
        part = self._receiving.get(kind)
        if part and time.monotonic() - part["active"] > PART_TTL_S:
            self._drop_receiving(kind)
            part = None
        if offset == 0 and transfer is None:
            self._drop_receiving(kind)
            if space and self._free_space() < space + SPACE_MARGIN:
                raise ShellyError("Not enough free disk space for this file")
            part = {
                "id": secrets.token_hex(16),
                "path": data_paths.FW_DIR / f"{prefix}{secrets.token_hex(8)}",
                "total": total,
                "size": 0,
            }
            self._receiving[kind] = part
        elif (
            not part
            or not isinstance(transfer, str)
            or not shelly.same_secret(transfer, part["id"])
            or part["total"] != total
        ):
            raise ShellyError("Transfer interrupted – please choose the file again")
        elif offset != part["size"]:
            self._drop_receiving(kind)
            raise ShellyError("Transfer interrupted (part out of order) – please choose the file again")
        part["active"] = time.monotonic()
        self._stop_idle_timer(part)  # not idle while a part arrives
        received = 0
        try:
            with part["path"].open("ab") as handle:
                async for chunk in chunks:
                    received += len(chunk)
                    if received > length:
                        raise ValueError("Part larger than announced")
                    # Worker thread: a slow disk never blocks the event loop
                    await asyncio.to_thread(handle.write, chunk)
            if received != length:
                raise ValueError("Transfer incomplete")
        except BaseException:
            self._drop_receiving(kind)
            raise
        part["size"] += received
        part["active"] = time.monotonic()
        if part["size"] < total:
            part["timer"] = asyncio.get_running_loop().call_later(PART_TTL_S, self._drop_idle, kind, part)
            return None
        del self._receiving[kind]
        return {"path": part["path"], "size": part["size"]}

    # --------------------------------------------------------------------------------------- Manual upload

    @staticmethod
    def _remove_file(staged: dict[str, Any]) -> None:
        """on_drop of a staged upload or import (also a used-up one): remove its temporary file."""
        staged["path"].unlink(missing_ok=True)

    def _staged(self, token: object) -> dict[str, Any]:
        """The staged upload for token, else ShellyError (expired: dropped, see Pending)."""
        staged = self._upload.get(token)
        if staged is None:
            raise ShellyError("No pending upload – please upload the file again")
        return staged

    def upload_types(self) -> dict[str, int]:
        """Firmware IDs an upload can be assigned to: those of known Gen2+ devices."""
        types: dict[str, int] = {}
        for dev in self.devices.values():
            if (dev.get("gen") or 1) >= 2 and dev.get("type"):
                types[dev["type"]] = max(types.get(dev["type"], 0), dev["gen"])
        return types

    async def stage_upload_part(
        self,
        chunks: AsyncIterator[bytes],
        filename: str,
        length: int | None,
        total: object,
        offset: object,
        transfer: object,
        user: str = "unknown",
    ) -> dict[str, Any]:
        """Step 1 of a manual upload: receive one part of the file (streamed to a
        temporary name, never held in memory as a whole; see _receive_part).

        total: size of the whole file, offset: position of this part, transfer: ID
        returned by the first part. Checks extension and size limits; after the last
        part the archive format (.zip), the SHA-256 and type/version hints from a
        manifest. Replaces an earlier staged upload. Returns {"transfer", "received"}
        while parts are missing, then the data for the confirmation form (no path)."""
        ext = Path(str(filename or "")).suffix.lower()
        if ext not in shelly_cloud.FW_EXTENSIONS:
            raise ValueError("Only .zip, .bin or .gbl firmware files can be uploaded")
        if not isinstance(total, int) or isinstance(total, bool) or total < shelly_cloud.MIN_FW_SIZE:
            raise ValueError("Firmware file implausibly small")
        if total > shelly_cloud.MAX_FW_SIZE:
            raise ValueError("Firmware larger than 64 MB")
        if not isinstance(length, int) or not isinstance(offset, int) or isinstance(offset, bool):
            raise ValueError("Invalid part of the file transfer")
        if self._upload_lock.locked():
            raise ShellyError("Another upload is in progress – please wait")
        async with self._upload_lock:
            if offset == 0:
                self._upload.drop()
            done = await self._receive_part("upload", UPLOAD_PREFIX, chunks, length, total, offset, transfer)
            if done is None:
                part = self._receiving["upload"]
                return {"transfer": part["id"], "received": part["size"]}
            path, size = done["path"], done["size"]
            try:
                if ext == ".zip" and not await asyncio.to_thread(zipfile.is_zipfile, path):
                    raise ValueError("The .zip file is not a valid ZIP archive")
                detected: dict[str, str | None] = (
                    await asyncio.to_thread(self._read_manifest, path) if ext == ".zip" else {}
                )
                sha = await asyncio.to_thread(shelly_cloud.sha256_of, path)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            name = clip(Path(str(filename)).name, 120)
            staged = {"path": path, "ext": ext, "sha256": sha, "size": size, "filename": name}
            token = self._upload.create(staged, UPLOAD_TTL_S, self._remove_file)
        log.info("Firmware upload staged by %s (%s, %d bytes, SHA-256 %s)", user, name, size, sha)
        stored = self._by_sha(sha)
        return {
            "token": token,
            "filename": name,
            "sha256": sha,
            "size": size,
            "detected": {"type": detected.get("type"), "version": detected.get("version")},
            "types": sorted(self.upload_types()),
            "duplicate": f"{stored.get('type')} {stored.get('version')}" if stored else None,
        }

    def confirm_upload(
        self, token: object, fw_type: object, version: object, expected_sha: object = None, user: str = "unknown"
    ) -> dict[str, Any]:
        """Step 2: register the staged file with the confirmed type and version.

        type: firmware ID of a known Gen2+ device; version: stable X.Y.Z, or a beta version
        X.Y.Z-betaN while the option beta_firmware is on (it is provided only when the
        Shelly update server offers exactly that version); an optional expected SHA-256
        must match the file (otherwise refused, the upload stays staged for a correction).
        A file or a type/version that is already stored is refused. Returns the new store entry."""
        staged = self._staged(token)
        types = self.upload_types()
        if not isinstance(fw_type, str) or fw_type not in types:
            raise ValueError("Choose the firmware ID of a known Gen2+ device")
        if not isinstance(version, str) or not (
            STABLE_VERSION_RE.fullmatch(version.strip())
            or (self.beta_firmware and BETA_VERSION_RE.fullmatch(version.strip()))
        ):
            if self.beta_firmware:
                raise ValueError("Version must be a release number such as 1.4.4 or a beta version such as 1.5.0-beta2")
            raise ValueError("Version must be a stable release number such as 1.4.4")
        version = version.strip()
        checked = False
        if expected_sha not in (None, ""):
            expected = str(expected_sha).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise ValueError("The SHA-256 must have 64 hexadecimal characters")
            if not hmac.compare_digest(expected, staged["sha256"]):
                raise ShellyError("The SHA-256 of the uploaded file does not match the entered value")
            checked = True
        name = f"{staged['sha256']}{staged['ext']}"
        known = self._by_sha(staged["sha256"])
        if known:
            raise ShellyError(f"This file is already stored as {known.get('type')} {known.get('version')}")
        if any(m.get("type") == fw_type and m.get("version") == version for m in self.firmware.values()):
            raise ShellyError(f"{fw_type} {version} is already stored")
        staged["path"].replace(data_paths.FW_DIR / name)  # same directory: atomic
        self._upload.take(token)
        self._register_firmware(
            name, fw_type, types[fw_type], version, staged["sha256"], staged["size"],
            source=SOURCE_UPLOAD, sha_checked=checked,
        )
        log.info("Firmware %s %s uploaded by %s (SHA-256 %s)", fw_type, version, user, staged["sha256"])
        self.events.add(
            "upload", type=fw_type, version=version, size=staged["size"], sha256=staged["sha256"],
            sha_checked=checked, user=user,
        )
        self.save()
        return {"name": name, **self.firmware[name]}

    def cancel_upload(self, token: object) -> None:
        """Discard the staged upload (Cancel in the confirmation form)."""
        if self._upload.get(token) is not None:
            self._upload.drop()

    # -------------------------------------------------------------------------------- Store export / import

    async def _prepare_sealing(self, slot: Pending, user: str) -> tuple[str, str]:
        """Generate an export password and derive its seal key (in a worker thread: scrypt
        takes a moment and much memory); the key stays in slot until the download
        (EXPORT_TTL_S), the password is kept nowhere. Returns (token, password)."""
        password = store_transfer.generate_password()
        salt = secrets.token_bytes(backup_store.SALT_BYTES)
        key = await asyncio.to_thread(backup_store.derive_key, password, salt)
        return slot.create({"key": key, "salt": salt, "user": user}, EXPORT_TTL_S), password

    async def prepare_export(self, user: str = "unknown") -> dict[str, Any]:
        """Step 1 of a store export (the firmware only): generate the export password
        and derive the seal key (see _prepare_sealing).

        The password is returned once (shown in the dialog) and kept nowhere. What can
        be refused is refused here, where the dialog shows it: the download itself
        runs through a browser link that cannot show an error. Returns {"token",
        "password", "files", "downloads", "uploads", "imports", "size", "filename",
        "expires_in"}."""
        if not self.firmware:
            raise ShellyError("The firmware store is empty – nothing to export")
        if self._free_space() < self.store_size() + SPACE_MARGIN:
            raise ShellyError(EXPORT_NO_SPACE)
        token, password = await self._prepare_sealing(self._export, user)
        sources = [self._source(m) for m in self.firmware.values()]
        return {
            "token": token,
            "password": password,
            "files": len(self.firmware),
            "downloads": sources.count(SOURCE_DOWNLOAD),
            "uploads": sources.count(SOURCE_UPLOAD),
            "imports": sources.count(SOURCE_IMPORT),
            "size": self.store_size(),
            "filename": time.strftime("shelly-firmware-store-%Y-%m-%d.zip"),
            "expires_in": EXPORT_TTL_S,  # seconds the download stays possible
        }

    async def build_export(self, token: object, app_version: str) -> tuple[Path, str]:
        """Step 2: write the export prepared with token to a temporary file, one for each
        request of the download (Pending.use: the token stays until DOWNLOAD_GRACE_S after one
        was sent completely, export_sent; at most DOWNLOAD_REQUESTS); logged and an event at the
        first request only. The requests build one after the other (_export_build_lock), so the
        free-space check of each counts the files written before it.
        Returns (path, download file name); the caller sends and deletes it."""
        pending = self._export.use(token)  # counted before the wait for the lock (no pause in between)
        if pending is None:
            raise ShellyError(EXPORT_EXPIRED)
        async with self._export_build_lock:  # the file of an earlier request is complete: _free_space counts it
            if self._free_space() < self.store_size() + SPACE_MARGIN:
                raise ShellyError(EXPORT_NO_SPACE)
            target = data_paths.FW_DIR / f"{EXPORT_PREFIX}{secrets.token_hex(8)}"
            snapshot = {n: dict(m) for n, m in self.firmware.items()}
            try:
                counts = await asyncio.to_thread(
                    store_transfer.build_export, data_paths.FW_DIR, snapshot, pending["key"], pending["salt"],
                    app_version, target,
                )
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        if first_request(pending):
            user = pending["user"]
            files, damaged = counts["files"], counts["damaged"]
            log.info("Firmware store exported by %s (%d files, %d damaged left out)", user, files, damaged)
            extra: dict[str, Any] = dict(counts)
            self.events.add("export", severity="warning" if counts["damaged"] else None, user=user, **extra)
        return target, time.strftime("shelly-firmware-store-%Y-%m-%d.zip")

    def export_sent(self, token: object) -> None:
        """The export of token was sent completely: its token serves its remaining requests
        manager_core.DOWNLOAD_GRACE_S more, then it is used up (Pending.sent; a later one is refused)."""
        self._export.sent(token)

    # ------------------------------------------------------------------------------- Backup export / import

    def _backups_size(self) -> int:
        """Bytes of the stored backups (about the size of their export)."""
        return sum(int(e.get("size") or 0) for e in self.backups.entries)

    async def prepare_backup_store_export(self, user: str = "unknown") -> dict[str, Any]:
        """Step 1 of a backup export (every stored backup of device settings, app and
        device backups, with their marks; never a key of a device backup): generate the
        export password and derive the seal key (see _prepare_sealing), returned once.
        Refused without backups or free disk space. Returns {"token", "password",
        "backups", "native_backups", "size", "filename", "expires_in"}; "native_backups"
        counts the device backups (the dialog offers their stored keys only then)."""
        entries = self.backups.entries
        if not entries:
            raise ShellyError("No backups stored – nothing to export")
        if self._free_space() < self._backups_size() + SPACE_MARGIN:
            raise ShellyError(EXPORT_NO_SPACE)
        token, password = await self._prepare_sealing(self._backup_store_export, user)
        return {
            "token": token,
            "password": password,
            "backups": len(entries),
            "native_backups": sum(1 for e in entries if e.get("kind") == backup_store.KIND_NATIVE),
            "size": self._backups_size(),
            "filename": time.strftime("shelly-backups-%Y-%m-%d.zip"),
            "expires_in": EXPORT_TTL_S,  # seconds the download stays possible
        }

    async def build_backup_store_export(self, token: object, app_version: str) -> tuple[Path, str]:
        """Step 2: write the backup export prepared with token to a temporary file, one for
        each request of the download, one after the other (as build_export, with
        _backup_export_build_lock; backup_store_export_sent ends it); every
        backup is encrypted with the key of the export password. Returns (path, download file
        name); the caller sends and deletes it."""
        pending = self._backup_store_export.use(token)  # counted before the wait for the lock (as build_export)
        if pending is None:
            raise ShellyError(EXPORT_EXPIRED)
        async with self._backup_export_build_lock:  # the file of an earlier request is complete (as build_export)
            if self._free_space() < self._backups_size() + SPACE_MARGIN:
                raise ShellyError(EXPORT_NO_SPACE)
            target = data_paths.FW_DIR / f"{EXPORT_PREFIX}{secrets.token_hex(8)}"
            listed = [dict(e) for e in self.backups.entries]
            backups, left_out = await asyncio.to_thread(self._export_backups, listed, pending["key"], pending["salt"])
            try:
                counts = await asyncio.to_thread(
                    store_transfer.build_backup_export, backups, pending["key"], pending["salt"], app_version, target
                )
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        if first_request(pending):
            user = pending["user"]
            damaged = len(left_out)
            native = sum(1 for e in listed if e.get("kind") == backup_store.KIND_NATIVE) - sum(
                1 for e in left_out if e.get("kind") == backup_store.KIND_NATIVE
            )
            log.info("Backups exported by %s (%d backups, %d damaged left out)", user, counts["backups"], damaged)
            self.events.add(
                "backup", severity="warning" if damaged else None, event="store_exported", backups=counts["backups"],
                native_backups=native, damaged=damaged, device=None, user=user,
            )
        return target, time.strftime("shelly-backups-%Y-%m-%d.zip")

    def backup_store_export_sent(self, token: object) -> None:
        """The backup export of token was sent completely: its token serves its remaining requests
        manager_core.DOWNLOAD_GRACE_S more, then it is used up (Pending.sent; a later one is refused)."""
        self._backup_store_export.sent(token)

    def _export_backups(
        self, entries: list[dict[str, Any]], key: bytes, salt: bytes
    ) -> tuple[list[tuple[str, bytes]], list[dict[str, Any]]]:
        """The stored backups of device settings (copies of their entries) as files of
        an export, each encrypted with the key of the export password: ([(path,
        content)], [entries of the backups that could not be read and are left out]); the
        path names the backup by its ID only, never its device (store_transfer.backup_path).
        Runs in a worker thread (reads and seals every file)."""
        files: list[tuple[str, bytes]] = []
        unreadable: list[dict[str, Any]] = []
        for entry in entries:
            try:
                content = self.backups.sealed_copy(entry, key, salt)
            except backup_store.BackupError as err:
                log.warning("Backup %s left out of the export: %s", entry["id"], err)
                unreadable.append(entry)
                continue
            files.append((store_transfer.backup_path(entry["id"]), content))
        return files, unreadable

    @staticmethod
    def _read_backups(
        staged: dict[str, Any], wanted: list[dict[str, Any]]
    ) -> tuple[list[tuple[dict[str, Any], dict[str, Any], bool]], int]:
        """The backups of a checked import, opened with the key of the export password:
        ([(meta, data, kept)], number of files that cannot be read – skipped and
        logged; also one nested too deeply to be handled). Runs in a worker thread (reads and
        decrypts every file)."""
        checked = staged["checked"]
        opened = []
        for entry in wanted:
            try:
                content = store_transfer.read_backup(staged["path"], checked["prefix"], entry)
                meta, data = backup_store.open_sealed(checked["key"], content, "not readable with the export password")
                opened.append((backup_store.clean_imported(meta, data), data, meta.get("kept") is True))
            except (ValueError, OSError, KeyError, zipfile.BadZipFile) as err:
                log.warning("Backup %s of the import skipped: %s", entry["path"], err)
            except RecursionError:
                log.warning("Backup %s of the import skipped: its content is nested too deeply", entry["path"])
        return opened, len(wanted) - len(opened)

    async def _import_backups(self, staged: dict[str, Any]) -> tuple[int, int, int]:
        """Store the backups of device settings of a checked import that are not
        stored yet, encrypted with the key of this app and marked as imported; a
        "Kept" mark comes with the backup. Reading and writing the files run in a
        worker thread, the index is written once. Returns (stored backups, backups
        that could not be read, backups whose file could not be written). A file whose
        backup has the ID of another file of the import but other content is counted as
        unreadable (its file would replace the other one)."""
        wanted = [e for e in staged["checked"]["backups"] if self.backups.get(e["id"]) is None]
        opened, unreadable = await asyncio.to_thread(self._read_backups, staged, wanted)
        new, seen, ids = [], set(), set()
        for clean, data, kept in opened:
            mark = (clean["mac"], clean["at"], clean["digest"])
            if mark in seen or self.backups.known(clean):  # same device, time and content: stored already
                continue
            if clean["id"] in ids:
                log.warning("Backup %s of the import skipped: another file of the import has its ID", clean["id"])
                unreadable += 1
                continue
            seen.add(mark)
            ids.add(clean["id"])
            new.append((clean, data, kept))
        written = await asyncio.to_thread(self.backups.write_many, new)
        return len(self.backups.list_many(written)), unreadable, len(new) - len(written)

    async def stage_backup_store_import_part(
        self, chunks: AsyncIterator[bytes], length: int | None, total: object, offset: object, transfer: object
    ) -> dict[str, Any]:
        """Step 1 of a backup import: receive one part of the export file like a store
        import (see stage_import_part; the size limit of the option import_max_mb, a
        combined export of earlier versions can be large), with the free disk space of
        the file itself. Replaces an earlier staged backup import, never a staged store
        import. Returns {"transfer", "received"} while parts are missing, then {"token",
        "size"}. Refused while the list of the backups could not be read
        (backup_store.BackupStore.check_marks)."""
        self.backups.check_marks()
        return await self._stage_archive(
            self._backup_store_import, BACKUP_STORE_IMPORT, BACKUP_IMPORT_PREFIX, 1, chunks, length, total, offset,
            transfer,
        )

    async def check_backup_store_import(self, token: object, password: object) -> dict[str, Any]:
        """Step 2: check the backups of the staged export completely (seal, every entry
        and file of the backups; the firmware of a combined export is left aside).
        Nothing is stored yet. Returns {"exported", "backups", "backups_new",
        "files_skipped"}: backups_new are those whose ID is not stored, files_skipped the
        firmware entries of a combined export that this import leaves out."""
        checked = await self._check_archive(self._backup_store_import, token, password, store_transfer.CONTENT_BACKUPS)
        return {
            "exported": checked["exported"],
            "backups": len(checked["backups"]),
            "backups_new": sum(1 for b in checked["backups"] if self.backups.get(b["id"]) is None),
            "files_skipped": checked["skipped"],
        }

    async def confirm_backup_store_import(
        self, token: object, user: str = "unknown", acknowledged: object = True, keep_first_start: object = False
    ) -> dict[str, int]:
        """Step 3: store the backups of the checked import that are not stored yet (see
        _import_backups). The same rules as a store import: refused during a check, one
        import at a time, no check or schedule run starts while it stores, acknowledged
        must be True (the seal proves no origin), the staged file is used up once the
        storing starts. Answers an open first-start question (see _answer_first_start).
        Returns {"backups", "same", "damaged", "files_skipped"}: stored, already stored,
        backups that could not be read or written, firmware entries left out."""
        if self.checking or self.device_checks:
            raise ShellyError("Not possible during a check – please try again afterwards")
        if self._import_lock.locked():
            raise ShellyError("Another import is in progress – please wait")
        async with self._import_lock:
            self._import_storing = True  # no check may start while the import stores (reserve_check)
            try:
                staged = self._staged_in(self._backup_store_import, token)
                checked = staged.get("checked")
                if not checked:
                    raise ShellyError("The file has not been checked yet")
                if acknowledged is not True:
                    raise ValueError("Confirmation incomplete")
                self.backups.check_marks()  # the marks of the import could not be saved
                self._backup_store_import.take(token)  # used from here on: removed in any case
                try:
                    stored, unreadable, unwritten = await self._import_backups(staged)
                finally:
                    self._remove_file(staged)
                self._answer_first_start(keep_first_start)
            finally:
                self._import_storing = False
        damaged = unreadable + unwritten
        counts = {
            "backups": stored, "same": len(checked["backups"]) - stored - damaged, "damaged": damaged,
            "files_skipped": checked["skipped"],
        }
        log.info("Backups imported by %s: %s", user, counts)
        self.events.add(
            "backup", severity="warning" if damaged else None, event="store_imported", device=None, user=user, **counts
        )
        self.save()
        return counts

    def cancel_backup_store_import(self, token: object) -> None:
        """Discard the staged backup import (Cancel in one of its dialogs)."""
        if self._backup_store_import.get(token) is not None:
            self._backup_store_import.drop()

    # -------------------------------------------------------------------------------- Import steps

    def _staged_in(self, slot: Pending, token: object) -> dict[str, Any]:
        """The staged import of slot for token, else ShellyError (expired: dropped, see Pending)."""
        staged = slot.get(token)
        if staged is None:
            raise ShellyError("No pending import – please choose the file again")
        return staged

    async def _stage_archive(
        self,
        slot: Pending,
        kind: str,
        prefix: str,
        space: int,
        chunks: AsyncIterator[bytes],
        length: int | None,
        total: object,
        offset: object,
        transfer: object,
    ) -> dict[str, Any]:
        """Receive one part of an export file for the import of slot (streamed to a
        temporary name, never held in memory; see _receive_part). Refused above the
        option import_max_mb or without space times its size of free disk space; one
        import transfer at a time (_import_lock). Replaces an earlier staged import of
        slot. Returns {"transfer", "received"} while parts are missing, then {"token",
        "size"}."""
        if not isinstance(total, int) or isinstance(total, bool) or total < 1:
            raise ValueError("Empty file")
        if total > self.import_max:
            raise ValueError(f"File larger than the maximum import size ({self.import_max // 1048576} MB, Settings)")
        if not isinstance(length, int) or not isinstance(offset, int) or isinstance(offset, bool):
            raise ValueError("Invalid part of the file transfer")
        if self._import_lock.locked():
            raise ShellyError("Another import is in progress – please wait")
        async with self._import_lock:
            if offset == 0:
                slot.drop()
            done = await self._receive_part(kind, prefix, chunks, length, total, offset, transfer, space=space * total)
            if done is None:
                part = self._receiving[kind]
                return {"transfer": part["id"], "received": part["size"]}
            path, size = done["path"], done["size"]
            if not await asyncio.to_thread(zipfile.is_zipfile, path):
                path.unlink(missing_ok=True)
                raise ValueError("The file is no ZIP archive")
            token = slot.create({"path": path, "size": size}, IMPORT_TTL_S, self._remove_file)
        return {"token": token, "size": size}

    async def _check_archive(self, slot: Pending, token: object, password: object, part: str) -> dict[str, Any]:
        """Check one part of the export staged in slot completely (store_transfer.read_export,
        in a worker thread) and keep the result with it for the confirmation."""
        if self._import_lock.locked():
            raise ShellyError("Another import is in progress – please wait")
        async with self._import_lock:
            staged = self._staged_in(slot, token)
            text = store_transfer.normalize_password(password)
            slot.renew()  # a long check of a large file must not run out of time
            checked: dict[str, Any] = await asyncio.to_thread(store_transfer.read_export, staged["path"], text, part)
            staged["checked"] = checked
            slot.renew()  # the confirmation gets the full time
        return checked

    def _answer_first_start(self, keep: object) -> None:
        """A confirmed import answers an open first-start question – unless keep is True
        (the welcome dialog, where the other import may follow): the question then stays
        open until the dialog closes it (skip_first_start), and no check starts meanwhile."""
        if not self.first_start_open:
            return
        if keep is True:
            self.first_start_imported = True
            return
        self.first_start_open = False
        self.first_start_imported = False
        self.schedule_changed.set()

    async def stage_import_part(
        self, chunks: AsyncIterator[bytes], length: int | None, total: object, offset: object, transfer: object
    ) -> dict[str, Any]:
        """Step 1 of a store import: receive one part of the export file (see
        _stage_archive) with about twice its size of free disk space (the file plus the
        firmware copied from it). Replaces an earlier staged store import, never a
        staged backup import. Returns {"transfer", "received"} while parts are missing,
        then {"token", "size"}."""
        return await self._stage_archive(
            self._import, "import", IMPORT_PREFIX, 2, chunks, length, total, offset, transfer
        )

    @staticmethod
    def _same_firmware(entry: dict[str, Any], stored: FirmwareMeta) -> bool:
        """The import entry names the same firmware ID and version as the stored file
        of the same SHA-256 – only then may it add data to it (changelog, marker)."""
        return bool(stored.get("type") == entry["type"] and stored.get("version") == entry["version"])

    def _classify(self, entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Compare checked entries with the store: new, already stored (same SHA-256;
        data that is missing here is added if ID and version match too, the source
        never changes) and conflicts (same firmware ID and version, different file:
        the stored file is kept)."""
        result: dict[str, list[dict[str, Any]]] = {"new": [], "same": [], "conflict": []}
        for entry in entries:
            stored = self._by_sha(entry["sha256"])
            if stored is not None:
                result["same"].append(entry)
            elif any(
                m.get("type") == entry["type"] and m.get("version") == entry["version"] for m in self.firmware.values()
            ):
                result["conflict"].append(entry)
            else:
                result["new"].append(entry)
        return result

    def _merge_note(self, entry: dict[str, Any]) -> str:
        """What an import adds to an already stored file (summary text)."""
        stored = self._by_sha(entry["sha256"]) or {}
        if not self._same_firmware(entry, stored):
            return ""  # another ID or version than the stored file: nothing is taken over
        notes = []
        if "changelog" in entry and "changelog" not in stored:
            notes.append("changelog added")
        if entry.get("intermediate") and stored.get("intermediate") is not True:
            notes.append("intermediate marker added")
        return ", ".join(notes)

    async def check_import(self, token: object, password: object) -> dict[str, Any]:
        """Step 2: check the firmware of the staged export completely (seal, every entry
        and file; the backups of a combined export are left aside) and compare it with
        the store. Nothing is stored yet. Returns the summary; "backups_skipped": the
        backups of a combined export that this import leaves out."""
        checked = await self._check_archive(self._import, token, password, store_transfer.CONTENT_FIRMWARE)
        groups = self._classify(checked["entries"])

        def brief(e: dict[str, Any], note: str = "") -> dict[str, Any]:
            """Summary row of an entry."""
            return {"type": e["type"], "version": e["version"], "gen": e["gen"], "source": e["source"], "note": note}

        return {
            "exported": checked["exported"],
            "files": len(checked["entries"]),
            "size": sum(e["size"] for e in checked["entries"]),
            "new": [brief(e) for e in groups["new"]],
            "same": [brief(e, self._merge_note(e)) for e in groups["same"]],
            "conflict": [brief(e) for e in groups["conflict"]],
            "backups_skipped": checked["skipped"],
        }

    async def confirm_import(
        self, token: object, user: str = "unknown", acknowledged: object = True, keep_first_start: object = False
    ) -> dict[str, int]:
        """Step 3: store the new files of the checked import, add missing data to
        already stored ones, keep conflicting stored files. Refused during a check
        (the store must not change then); while it runs no check can start. Answers
        an open first-start question (see _answer_first_start). The backups of a
        combined export are left out (counted as "backups_skipped").

        The seal only proves that the creator of the file knew its password, not who
        made it: every new file gets the source SOURCE_IMPORT, whatever the manifest
        says (see _stored_firmware and _store_offer), and an import never changes the
        source of a stored file. acknowledged: the user stated to have created the export
        or to trust its source (the web UI passes the checkbox; False is refused). Once
        the copying starts the staged file is used up: it is removed in any case."""
        if self.checking or self.device_checks:
            raise ShellyError("Not possible during a check – please try again afterwards")
        if self._import_lock.locked():
            raise ShellyError("Another import is in progress – please wait")
        async with self._import_lock:
            self._import_storing = True  # no check may start while the store changes (reserve_check)
            try:
                staged = self._staged_in(self._import, token)
                checked = staged.get("checked")
                if not checked:
                    raise ShellyError("The file has not been checked yet")
                if acknowledged is not True:
                    raise ValueError("Confirmation incomplete")
                groups = self._classify(checked["entries"])
                # The sizes are sealed; a compressed archive can unpack to more than its size
                if self._free_space() < sum(e["size"] for e in groups["new"]) + SPACE_MARGIN:
                    raise ShellyError("Not enough free disk space for the files of this import")
                # Used from here on: no expiry while the files are copied, removed in any case
                self._import.take(token)
                try:
                    stored = 0
                    for entry in groups["new"]:
                        name = f"{entry['sha256']}{entry['ext']}"
                        part = data_paths.FW_DIR / f"{PART_PREFIX}import-file-{secrets.token_hex(6)}"
                        try:
                            await asyncio.to_thread(
                                store_transfer.extract_entry, staged["path"], checked["prefix"], entry, part
                            )
                            part.replace(data_paths.FW_DIR / name)  # same directory: atomic
                        except BaseException:
                            part.unlink(missing_ok=True)
                            self.save()
                            raise
                        self._register_firmware(
                            name, entry["type"], entry["gen"], entry["version"], entry["sha256"], entry["size"],
                            source=SOURCE_IMPORT,
                        )
                        meta = self.firmware[name]
                        if entry["downloaded"]:
                            meta["downloaded"] = entry["downloaded"]  # original date of the download / upload
                        if entry.get("intermediate"):
                            meta["intermediate"] = True
                        if "changelog" in entry:
                            meta["changelog"] = entry["changelog"]
                        stored += 1
                    merged = 0
                    for entry in groups["same"]:
                        known = self._by_sha(entry["sha256"])
                        if known is None or not self._merge_note(entry):
                            continue
                        meta = known
                        if "changelog" in entry and "changelog" not in meta:
                            meta["changelog"] = entry["changelog"]
                        if entry.get("intermediate"):
                            meta["intermediate"] = True
                        merged += 1
                finally:
                    self._remove_file(staged)
                self._answer_first_start(keep_first_start)
            finally:
                self._import_storing = False
        counts: dict[str, Any] = {
            "stored": stored, "updated": merged, "same": len(groups["same"]), "conflicts": len(groups["conflict"]),
            "backups_skipped": checked["skipped"],
        }
        log.info("Firmware store imported by %s: %s", user, counts)
        self.events.add(
            "import", severity="warning" if counts["conflicts"] else None, user=user,
            conflicts_list=[f"{e['type']} {e['version']}" for e in groups["conflict"]][:50], **counts,
        )
        self.save()
        return counts

    def cancel_import(self, token: object) -> None:
        """Discard the staged import (Cancel in one of the import dialogs)."""
        if self._import.get(token) is not None:
            self._import.drop()

    def skip_first_start(self, user: str = "unknown") -> None:
        """First-start question answered with "Skip", or closed after an import that
        kept it open (see _answer_first_start; logged as skipped only without such an
        import): checks may run from now on."""
        if not self.first_start_open:
            return
        self.first_start_open = False
        if self.first_start_imported:
            log.info("First-start import question closed by %s after an import", user)
        else:
            log.info("First-start import question skipped by %s", user)
            self.events.add("setup", action="skipped", user=user)
        self.first_start_imported = False
        self.save()
        self.schedule_changed.set()

    async def announce_first_start(self) -> None:
        """One HA notification while the first-start question is open (sent once; a
        notification Home Assistant did not accept is tried again at the next start)."""
        if not self.first_start_open or self.first_start_notified:
            return
        sent = await self.notify(
            "Firmware Manager for Shelly",
            "Import a firmware store or backups, or skip it in the app – no check runs until then.",
            "shelly_firmware_manager_first_start",
        )
        if sent:
            self.first_start_notified = True
            self.save()
