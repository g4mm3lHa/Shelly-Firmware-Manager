"""Firmware store export/import: seal and password, unchanged files, re-packed
archives, new / already stored / conflicting entries, limits, first-start question.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet); no network is used."""

import asyncio
import hashlib
import io
import json
import os
import re
import threading
import time
import zipfile

import backup_store
import data_paths
import manager_core
import manager_store
import manager_transfer
import pytest
import store_transfer
import web_base
import web_ui
from aiohttp.test_utils import TestClient, TestServer
from conftest import OPTIONS, A
from helpers import AppServer, chunks, reset_after_head, stage_import, store
from shelly import ShellyError
from store_transfer import TransferError


async def export_bytes(mgr):
    """Export the store; returns (ZIP bytes, password)."""
    prepared = await mgr.prepare_export("tester")
    path, filename = await mgr.build_export(prepared["token"], "3.4.0")
    data = path.read_bytes()
    path.unlink()
    assert filename.startswith("shelly-firmware-store-") and filename.endswith(".zip")
    return data, prepared["password"]


async def stage(mgr, data):
    """Stage an export file in one part (the route receives it in parts)."""
    return (await stage_import(mgr, chunks(data), len(data)))["token"]


def forget_store(mgr):
    """Empty the store (files and entries), like a fresh installation."""
    for name in list(mgr.firmware):
        (data_paths.FW_DIR / name).unlink(missing_ok=True)
    mgr.firmware.clear()


def rewrite(data, change):
    """Re-pack an export; change(name, bytes) returns the new bytes of a member."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info.filename, change(info.filename, src.read(info.filename)))
    return out.getvalue()


async def test_export_layout_and_roundtrip_keeps_date_and_marks_files_imported(mgr, net):
    """Readable layout with manifest and checksums (the source in the manifest and the
    file name); an import into an empty store restores every file with its date and
    changelog, but as unverified imported file (source import, no HTTPS marker): the
    seal does not prove who made the export."""
    down, _ = store(mgr, "Plus1", "1.3.0")
    up, _ = store(mgr, "Plus1", "1.2.0", source=manager_core.SOURCE_UPLOAD)
    gen1, _ = store(mgr, "SHSW-1", "1.13.0", gen=1)
    imp, _ = store(mgr, "Plus1", "1.1.0", source=manager_core.SOURCE_IMPORT)
    mgr.firmware[down]["downloaded"] = 1735787045
    mgr.firmware[down]["changelog"] = {"date": "2025-01-01", "entries": [{"text": "Fix", "models": ["Plus1"]}]}
    before = {n: dict(m) for n, m in mgr.firmware.items()}
    data, password = await export_bytes(mgr)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
    assert {"manifest.json", "SHA256SUMS.txt"} <= names
    assert "Gen2+/Plus1/Plus1-1.3.0.zip" in names
    assert "Gen2+/Plus1/Plus1-1.2.0-upload.zip" in names
    assert "Gen2+/Plus1/Plus1-1.1.0-import.zip" in names
    assert any(n.startswith("Gen1/SHSW-1/SHSW-1-v1.13.0") for n in names)
    assert all(not n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())

    forget_store(mgr)
    token = await stage(mgr, data)
    summary = await mgr.check_import(token, password.lower())  # case and spaces do not matter
    assert summary["files"] == 4 and len(summary["new"]) == 4 and not summary["same"] and not summary["conflict"]
    assert {e["version"]: e["source"] for e in summary["new"]} == {
        "1.3.0": "download", "1.2.0": "upload", "1.13.0": "download", "1.1.0": "import"
    }
    assert not mgr.firmware  # nothing stored before the confirmation
    counts = await mgr.confirm_import(token, "tester")
    assert counts["stored"] == 4 and counts["conflicts"] == 0
    for name in (down, up, gen1, imp):
        meta = mgr.firmware[name]
        assert (data_paths.FW_DIR / name).is_file()
        for key in ("type", "gen", "version", "sha256", "size", "downloaded"):
            assert meta.get(key) == before[name].get(key), key
        assert meta["source"] == manager_core.SOURCE_IMPORT and meta["https"] is None and "sha_checked" not in meta
    assert mgr.firmware[down]["changelog"]["entries"][0]["text"] == "Fix"
    assert [e for e in mgr.events.list() if e["kind"] == "import"][0]["user"] == "tester"
    assert not any(n.startswith((manager_transfer.IMPORT_PREFIX, manager_transfer.EXPORT_PREFIX)) for n in os_listdir())


def os_listdir():
    return [p.name for p in data_paths.FW_DIR.iterdir()]


async def test_repacked_archive_without_changes_is_accepted(mgr, net):
    """Unpacked and packed again (other compression): accepted, files unchanged."""
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    token = await stage(mgr, rewrite(data, lambda _n, b: b))
    assert len((await mgr.check_import(token, password))["new"]) == 1


async def test_changed_file_or_manifest_or_password_is_refused(mgr, net):
    """A changed firmware file, a changed manifest or a wrong password: refused
    before anything is stored."""
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)

    def flip(name, content):
        return content[:-1] + bytes([content[-1] ^ 1]) if name.endswith("1.3.0.zip") else content

    token = await stage(mgr, rewrite(data, flip))
    with pytest.raises(TransferError, match="changed since the export"):
        await mgr.check_import(token, password)

    def edit_manifest(name, content):
        if name != "manifest.json":
            return content
        body = json.loads(content)
        body["entries"][0]["source"] = "upload" if body["entries"][0]["source"] == "download" else "download"
        return json.dumps(body).encode()

    token = await stage(mgr, rewrite(data, edit_manifest))
    with pytest.raises(TransferError, match="Wrong export password"):
        await mgr.check_import(token, password)

    token = await stage(mgr, data)
    with pytest.raises(TransferError, match="Wrong export password"):
        await mgr.check_import(token, "AAAA-AAAA-AAAA-AAAA-AAAA")
    with pytest.raises(TransferError, match="Enter the export password"):
        await mgr.check_import(token, "  ")
    with pytest.raises(ShellyError, match="not been checked"):
        await mgr.confirm_import(token)
    assert not mgr.firmware


async def test_same_and_conflicting_files(mgr, net):
    """Same SHA-256: not stored twice, missing data is added, the source stays (an
    upload never becomes a download). Same firmware ID and version with another file:
    the stored one is kept."""
    keep, _ = store(mgr, "Plus1", "1.3.0")
    other, _ = store(mgr, "Plus1", "1.4.0")
    mgr.firmware[keep]["changelog"] = {"date": "2025-01-01", "entries": [{"text": "Fix", "models": []}]}
    data, password = await export_bytes(mgr)

    # Receiving store: 1.3.0 as an upload without changelog, 1.4.0 as a different file
    forget_store(mgr)
    store(mgr, "Plus1", "1.3.0", source=manager_core.SOURCE_UPLOAD)
    mgr.firmware[keep]["sha_checked"] = True
    conflict, _ = store(mgr, "Plus1", "1.4.0", content=b"another file" * 500)
    token = await stage(mgr, data)
    summary = await mgr.check_import(token, password)
    assert not summary["new"]
    assert [(e["version"], e["note"]) for e in summary["same"]] == [
        ("1.3.0", "changelog added")
    ]
    assert [e["version"] for e in summary["conflict"]] == ["1.4.0"]
    counts = await mgr.confirm_import(token)
    assert counts == {"stored": 0, "updated": 1, "same": 1, "conflicts": 1, "backups_skipped": 0}
    assert mgr.firmware[keep]["source"] == manager_core.SOURCE_UPLOAD and mgr.firmware[keep]["sha_checked"] is True
    assert mgr.firmware[keep]["changelog"]["entries"][0]["text"] == "Fix"
    assert other not in mgr.firmware and conflict in mgr.firmware  # stored file kept
    event = [e for e in mgr.events.list() if e["kind"] == "import"][0]
    assert event["severity"] == "warning" and event["conflicts_list"] == ["Plus1 1.4.0"]


async def test_sealed_foreign_file_never_replaces_the_manufacturer_file(mgr, net):
    """A correctly sealed export of a stranger (own password, own file labelled as a
    download over HTTPS of the version the server will offer) – also at the first
    start: the file is stored as unverified import, the check downloads the
    manufacturer's file the offer URL names, and the import is not offered."""
    foreign, foreign_sha = store(mgr, "Plus1", "1.5.0", content=b"foreign firmware" * 5000)
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    mgr.first_start_open = True
    token = await stage(mgr, data)
    summary = await mgr.check_import(token, password)
    assert summary["new"][0]["source"] == "download"  # what the creator claims
    assert (await mgr.confirm_import(token))["stored"] == 1 and not mgr.first_start_open
    assert mgr.firmware[foreign]["source"] == manager_core.SOURCE_IMPORT and mgr.firmware[foreign]["https"] is None
    mgr.devices[A] = {"name": "Kitchen"}
    await mgr.check_device(A)
    dev = mgr.devices[A]
    assert net.downloads == 1 and dev["sha256"] != foreign_sha and dev["offer_source"] == "manufacturer"
    assert mgr.firmware[foreign]["source"] == manager_core.SOURCE_IMPORT  # still unverified


async def test_import_never_turns_an_upload_into_a_download(mgr, net):
    """An export listing the SHA-256 of a stored upload as a download changes nothing
    of the upload's source or SHA-256 marker."""
    name, _ = store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    mgr.firmware[name].update(source=manager_core.SOURCE_UPLOAD, https=None, sha_checked=False)
    token = await stage(mgr, data)
    summary = await mgr.check_import(token, password)
    assert summary["same"][0]["note"] == ""
    assert (await mgr.confirm_import(token))["updated"] == 0
    assert mgr.firmware[name]["source"] == manager_core.SOURCE_UPLOAD and mgr.firmware[name]["sha_checked"] is False
    assert mgr.firmware_list()[0]["source"] == "upload" and mgr.firmware_list()[0]["https"] is None


async def test_import_adds_data_only_to_the_same_firmware_id_and_version(mgr, net):
    """Same SHA-256 but another ID or version in the export: counted as already stored,
    nothing is taken over (no foreign changelog or marker for a genuine file)."""
    name, _ = store(mgr, "Plus1", "1.3.0")
    mgr.firmware[name].update(changelog={"date": "2025-01-01", "entries": [{"text": "Foreign", "models": []}]},
                              intermediate=True)
    data, password = await export_bytes(mgr)
    mgr.firmware[name] = {**mgr.firmware[name], "version": "1.3.1"}  # receiving store: other version
    mgr.firmware[name].pop("changelog")
    mgr.firmware[name].pop("intermediate")
    token = await stage(mgr, data)
    summary = await mgr.check_import(token, password)
    assert len(summary["same"]) == 1 and summary["same"][0]["note"] == ""
    assert (await mgr.confirm_import(token))["updated"] == 0
    assert "changelog" not in mgr.firmware[name] and "intermediate" not in mgr.firmware[name]


async def test_confirmed_import_drops_its_changelog(mgr, net):
    """An imported file confirmed by the offer URL loses the changelog of the import:
    the one of the Shelly documentation is requested instead."""
    from conftest import vendor_content

    name, _ = store(mgr, "Plus1", "1.5.0", source=manager_core.SOURCE_IMPORT, content=vendor_content("1.5.0"))
    mgr.firmware[name]["changelog"] = {"date": "2025-01-01", "entries": [{"text": "Foreign", "models": []}]}
    mgr.devices[A] = {"name": "Kitchen"}
    await mgr.check_device(A)
    assert mgr.firmware[name]["source"] == manager_core.SOURCE_DOWNLOAD and "changelog" not in mgr.firmware[name]


def test_seal_that_is_no_hex_text_is_a_wrong_password(tmp_path):
    """A seal with other characters (e.g. non-ASCII) is refused like a wrong one."""
    archive = tmp_path / "x.zip"
    body = {
        "format": store_transfer.FORMAT, "format_version": store_transfer.FORMAT_VERSION, "app_version": "1",
        "exported": 1, "kdf": {"name": "scrypt", **backup_store.SCRYPT, "salt": "0" * 32}, "entries": [],
    }
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("manifest.json", json.dumps({**body, "seal": "ü" * 64}))
    with pytest.raises(TransferError, match="Wrong export password"):
        store_transfer.read_export(archive, "AAAA")


async def test_gen1_is_imported_even_when_gen1_is_off(mgr, net):
    """Gen1 files are imported independent of the Gen1 options."""
    store(mgr, "SHSW-25", "1.14.0", gen=1)
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    mgr.gen1_enabled = False
    token = await stage(mgr, data)
    await mgr.check_import(token, password)
    assert (await mgr.confirm_import(token))["stored"] == 1


async def test_damaged_files_are_left_out_of_the_export(mgr, net):
    """A stored file that no longer matches its SHA-256 is not exported (warning)."""
    good, _ = store(mgr, "Plus1", "1.3.0")
    bad, _ = store(mgr, "Plus1", "1.2.0")
    (data_paths.FW_DIR / bad).write_bytes(b"damaged")
    data, password = await export_bytes(mgr)
    event = [e for e in mgr.events.list() if e["kind"] == "export"][0]
    assert event["damaged"] == 1 and event["files"] == 1 and event["severity"] == "warning"
    forget_store(mgr)
    token = await stage(mgr, data)
    assert [e["version"] for e in (await mgr.check_import(token, password))["new"]] == ["1.3.0"]


async def test_pending_drops_at_its_time_and_keeps_on_a_wrong_token(tmp_path):
    """One rule for every token of a dialog: a wrong token drops nothing, the time drops
    the payload by itself (and on_drop removes its file), take uses it up."""
    pending = manager_core.Pending()
    file = tmp_path / "staged"
    file.write_bytes(b"x")
    token = pending.create({"path": file}, 0.05, lambda p: p["path"].unlink())
    assert pending.get("0" * 32) is None and pending.get(None) is None and pending.get(token) == {"path": file}
    await asyncio.sleep(0.1)
    assert pending.payload is None and not file.exists()  # dropped without another access
    token = pending.create({"n": 1}, 60)
    second = pending.create({"n": 2}, 60)
    assert pending.get(token) is None and pending.take(second) == {"n": 2} and pending.get(second) is None


def test_pending_serves_a_download_link_a_few_requests():
    """Download through a link: its token serves DOWNLOAD_REQUESTS requests (use), the last of them
    leaves nothing held; take (the file sent completely) ends it before; a wrong token uses nothing."""
    assert manager_core.DOWNLOAD_REQUESTS == 3
    pending = manager_core.Pending()
    token = pending.create({"n": 1}, 60)
    assert pending.use("0" * 32) is None
    assert [pending.use(token) for _ in range(4)] == [{"n": 1}] * 3 + [None]
    assert pending.payload is None
    token = pending.create({"n": 2}, 60)
    assert pending.use(token) == {"n": 2} and pending.take(token) == {"n": 2} and pending.use(token) is None
    payload = {"n": 3}
    assert manager_core.first_request(payload) and not manager_core.first_request(payload)


def test_pending_serves_a_sent_download_a_short_time_more():
    """Download through a link sent completely (sent): its token serves its remaining requests
    DOWNLOAD_GRACE_S more – still DOWNLOAD_REQUESTS at most, never beyond its time, not extended by
    another complete transfer, a wrong token changes nothing –, then nothing is held (without on_drop:
    the download used what the payload names)."""
    assert manager_core.DOWNLOAD_GRACE_S == 30
    pending, dropped = manager_core.Pending(), []
    token = pending.create({"n": 1}, 600, dropped.append)
    assert pending.use(token) == {"n": 1}
    pending.sent("0" * 32)
    assert pending._deadline - time.monotonic() > manager_core.DOWNLOAD_GRACE_S  # another token: unchanged
    pending.sent(token)
    deadline = pending._deadline
    assert 0 < deadline - time.monotonic() <= manager_core.DOWNLOAD_GRACE_S
    assert pending.use(token) == {"n": 1}  # the download manager's request
    pending.sent(token)
    assert pending._deadline == deadline  # not extended
    pending._deadline -= manager_core.DOWNLOAD_GRACE_S  # the time after the complete transfer is over
    assert pending.use(token) is None and pending.payload is None and dropped == []
    token = pending.create({"n": 2}, 600)
    pending.use(token)
    pending.sent(token)
    assert [pending.use(token) for _ in range(3)] == [{"n": 2}] * 2 + [None]  # still DOWNLOAD_REQUESTS at most
    token = pending.create({"n": 3}, 10)
    pending.sent(token)
    assert pending._deadline - time.monotonic() <= 10  # never beyond its time


async def test_export_token_serves_until_sent_and_expires(mgr, net, monkeypatch):
    """The token of an export serves another request (its own file, the same password) until
    DOWNLOAD_GRACE_S after one was sent completely (export_sent), at most DOWNLOAD_REQUESTS of them,
    logged as one export; an expired or unknown token is refused (and leaves the prepared export); an
    empty store has nothing to export."""
    with pytest.raises(ShellyError, match="empty"):
        await mgr.prepare_export()
    store(mgr, "Plus1", "1.3.0")
    prepared = await mgr.prepare_export()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export("0" * 32, "3.4.0")
    first, _ = await mgr.build_export(prepared["token"], "3.4.0")
    second, _ = await mgr.build_export(prepared["token"], "3.4.0")
    assert first != second and first.exists() and second.exists()  # one file per request
    for path in (first, second):  # each a complete export sealed with the password of the dialog
        token = await stage(mgr, path.read_bytes())
        assert (await mgr.check_import(token, prepared["password"]))["files"] == 1
        mgr.cancel_import(token)
        path.unlink()
    assert len([e for e in mgr.events.list() if e["kind"] == "export"]) == 1
    mgr.export_sent(prepared["token"])
    path, _ = await mgr.build_export(prepared["token"], "3.4.0")  # within DOWNLOAD_GRACE_S: its last request
    path.unlink()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export(prepared["token"], "3.4.0")
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)  # no time after a complete transfer
    prepared = await mgr.prepare_export()
    path, _ = await mgr.build_export(prepared["token"], "3.4.0")
    path.unlink()
    mgr.export_sent(prepared["token"])
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export(prepared["token"], "3.4.0")
    store(mgr, "Plus1", "1.3.0")
    prepared = await mgr.prepare_export()
    for _ in range(manager_core.DOWNLOAD_REQUESTS):
        path, _ = await mgr.build_export(prepared["token"], "3.4.0")
        path.unlink()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export(prepared["token"], "3.4.0")
    monkeypatch.setattr(manager_transfer, "EXPORT_TTL_S", 0)
    prepared = await mgr.prepare_export()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export(prepared["token"], "3.4.0")


async def test_import_limits(mgr, net, monkeypatch):
    """Size limit of the option, announced size, no ZIP, free disk space, token."""
    mgr.import_max = 1000
    with pytest.raises(ValueError, match="maximum import size"):
        await stage_import(mgr, chunks(b"x" * 1001), 1001)
    with pytest.raises(ValueError, match="larger than announced"):
        await stage_import(mgr, chunks(b"x" * 600), 500)
    with pytest.raises(ValueError, match="no ZIP"):
        await stage_import(mgr, chunks(b"x" * 500), 500)
    with pytest.raises(ValueError, match="Empty"):
        await stage_import(mgr, chunks(b""), 0)
    monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 0)
    with pytest.raises(ShellyError, match="free disk space"):
        await stage_import(mgr, chunks(b"x" * 500), 500)
    with pytest.raises(ShellyError, match="No pending import"):
        await mgr.check_import("0" * 32, "x")
    assert not any(n.startswith(manager_transfer.IMPORT_PREFIX) for n in os_listdir())


async def test_no_zip_export_or_foreign_zip(mgr, net):
    """A ZIP without manifest is refused with a clear message."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("a.txt", "x")
    token = await stage(mgr, buf.getvalue())
    with pytest.raises(TransferError, match="manifest.json missing"):
        await mgr.check_import(token, "AAAA")


def damaged_deflate(members, damaged):
    """A ZIP of members (name -> bytes, deflated) whose entry `damaged` holds a broken
    deflate stream of its stored size (an invalid block type)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    data = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as archive:
        info = archive.getinfo(damaged)
    start = info.header_offset + 30 + len(info.filename.encode())
    start += int.from_bytes(data[info.header_offset + 28 : info.header_offset + 30], "little")
    data[start : start + info.compress_size] = b"\xff" * info.compress_size
    return bytes(data)


def test_damaged_deflate_stream_is_a_transfer_error(tmp_path):
    """Import of an export (store and backups): a broken deflate stream in the manifest or in
    a file is refused with a message (no error of the server); the type hints of an upload
    are simply left empty."""
    content = b"x" * 5000
    entry = {"path": "Backups/file.sfmb", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    path = tmp_path / "damaged.zip"
    path.write_bytes(damaged_deflate({"manifest.json": b"{}", entry["path"]: content}, entry["path"]))
    with pytest.raises(TransferError, match="changed since the check"):
        store_transfer.read_backup(path, "", entry)
    with pytest.raises(TransferError, match="changed since the check"):
        store_transfer.extract_entry(path, "", entry, tmp_path / "out.bin")
    assert not (tmp_path / "out.bin").exists()
    manifest = json.dumps({"format": store_transfer.FORMAT, "name": "Plus1", "version": "1.4.0"}).encode() * 50
    path.write_bytes(damaged_deflate({"manifest.json": manifest}, "manifest.json"))
    with pytest.raises(TransferError, match="no readable firmware store export .error"):
        store_transfer.read_export(path, "AAAA")
    assert manager_store.FirmwareStore._read_manifest(path) == {"type": None, "version": None}


BACKUP_ID = "0123456789abcdef"  # ID of a backup in the path tests


@pytest.mark.parametrize("path", [f"Backups/{BACKUP_ID}.sfmb", f"Backups/AABBCC00000A/{BACKUP_ID}.sfmb"],
                         ids=["by-id", "device-folder"])
def test_backup_paths_of_both_layouts_are_imported(tmp_path, path):
    """A backup export names a backup by its ID only (Backups/<id>.sfmb, backup_path); one of
    an earlier version with a folder per device (Backups/<MAC>/<id>.sfmb) is read the same
    way: the ID comes from the path, the content is checked by its sealed size and SHA-256."""
    content = b"sealed backup" * 10
    salt = bytes(backup_store.SALT_BYTES)
    target = tmp_path / "backups.zip"
    store_transfer.build_backup_export([(path, content)], backup_store.derive_key("AAAA", salt), salt, "3.15.0", target)
    checked = store_transfer.read_export(target, "AAAA", store_transfer.CONTENT_BACKUPS)
    assert checked["backups"] == [
        {"path": path, "id": BACKUP_ID, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    ]
    assert store_transfer.read_backup(target, checked["prefix"], checked["backups"][0]) == content
    assert store_transfer.backup_path(BACKUP_ID) == f"Backups/{BACKUP_ID}.sfmb"


@pytest.mark.parametrize("path", [
    f"Backups/aabbcc00000a/{BACKUP_ID}.sfmb",  # MAC folder in lower case
    f"Backups/AABBCC00000/{BACKUP_ID}.sfmb",  # MAC folder too short
    f"Backups/AABBCC00000A/AABBCC00000A/{BACKUP_ID}.sfmb",  # two folders
    f"Backups/../{BACKUP_ID}.sfmb",
    f"/Backups/{BACKUP_ID}.sfmb",
    f"{BACKUP_ID}.sfmb",
    f"backups/{BACKUP_ID}.sfmb",
    "Backups/0123456789ABCDEF.sfmb",  # ID in upper case
    "Backups/0123456789abcde.sfmb",  # ID too short
    f"Backups/{BACKUP_ID}.zip",
    f"Backups/{BACKUP_ID}.sfmb/",
    f"Backups/{BACKUP_ID}.sfmb\n",
])
def test_other_backup_paths_are_refused(path):
    """A backup path outside both layouts is refused as a damaged manifest, even sealed."""
    raw = {"path": path, "sha256": "a" * 64, "size": 10}
    with pytest.raises(TransferError, match="invalid file path"):
        store_transfer._clean_backup(raw)


async def test_import_refused_during_a_check(mgr, net, monkeypatch):
    """The store must not change while a check runs."""
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    token = await stage(mgr, data)
    await mgr.check_import(token, password)
    monkeypatch.setattr(type(mgr), "checking", property(lambda self: getattr(self, "busy_for_test", False)))
    mgr.busy_for_test = True
    with pytest.raises(ShellyError, match="during a check"):
        await mgr.confirm_import(token)
    mgr.busy_for_test = False
    real = type(mgr)._free_space
    monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 0)
    with pytest.raises(ShellyError, match="free disk space"):
        await mgr.confirm_import(token)
    monkeypatch.setattr(type(mgr), "_free_space", real)
    assert (await mgr.confirm_import(token))["stored"] == 1


async def test_first_start_question(mgr, net):
    """While open: checks are blocked, one notification; answered by Skip or by an
    import, and kept in state.json."""
    mgr.first_start_open = True
    for args in (("all",), ("device", A)):
        with pytest.raises(ShellyError, match="first-start question"):
            mgr.reserve_check(*args)
    await mgr.announce_first_start()
    await mgr.announce_first_start()
    assert [a[2] for a in mgr.notified] == ["shelly_firmware_manager_first_start"]
    mgr.skip_first_start("tester")
    assert not mgr.first_start_open and mgr.schedule_changed.is_set()
    saved = json.loads(data_paths.STATE_FILE.read_text())
    assert saved["first_start_open"] is False and saved["first_start_notified"] is True
    assert [e for e in mgr.events.list() if e["kind"] == "setup"][0]["action"] == "skipped"

    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    mgr.first_start_open = True
    mgr.schedule_changed.clear()
    token = await stage(mgr, data)
    await mgr.check_import(token, password)
    await mgr.confirm_import(token)
    assert not mgr.first_start_open and mgr.schedule_changed.is_set()


async def test_welcome_dialog_keeps_the_question_open_for_the_other_import(mgr, net):
    """An import of the welcome dialog ("keep_first_start") leaves the question open, so
    no check starts before the other import; closing the dialog answers it without a
    "skipped" entry. Without an import the same call is a Skip."""
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    mgr.first_start_open = True
    mgr.schedule_changed.clear()
    token = await stage(mgr, data)
    await mgr.check_import(token, password)
    assert (await mgr.confirm_import(token, "tester", True, keep_first_start=True))["stored"] == 1
    assert mgr.first_start_open and not mgr.schedule_changed.is_set() and mgr.first_start_imported
    with pytest.raises(ShellyError, match="first-start question"):
        mgr.reserve_check("all")
    restarted = type(mgr)(dict(OPTIONS), session=None, token="t")  # a restart before the dialog is closed
    assert restarted.first_start_open and restarted.first_start_imported
    restarted.skip_first_start("tester")
    assert not [e for e in restarted.events.list() if e["kind"] == "setup"]
    mgr.skip_first_start("tester")
    assert not mgr.first_start_open and mgr.schedule_changed.is_set() and not mgr.first_start_imported
    assert not [e for e in mgr.events.list() if e["kind"] == "setup"]
    mgr.first_start_open = True
    mgr.skip_first_start("tester")
    assert [e["action"] for e in mgr.events.list() if e["kind"] == "setup"] == ["skipped"]


def test_password_format_and_normalization():
    """Generated: 5 groups of 4 characters; spaces and case do not matter."""
    password = store_transfer.generate_password()
    assert len(password.split("-")) == 5 and all(len(p) == 4 for p in password.split("-"))
    assert store_transfer.normalize_password(f"  {password.lower()} ") == password


async def send_parts(stage, data, size, **kwargs):
    """Send data in parts of size through stage(chunks, length, total, offset,
    transfer, ...); returns the answers of all parts."""
    answers, transfer = [], None
    for offset in range(0, len(data), size):
        part = data[offset : offset + size]
        answer = await stage(chunks(part), len(part), len(data), offset, transfer, **kwargs)
        transfer = answer.get("transfer")
        answers.append(answer)
    return answers


async def test_import_in_parts(mgr, net, monkeypatch):
    """Files above the Ingress body limit arrive in parts: the import continues at the
    received size and is staged after the last part."""
    monkeypatch.setattr(manager_transfer, "PART_MAX", 4096)
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    answers = await send_parts(mgr.stage_import_part, data, 4096)
    assert len(answers) > 2 and answers[0]["received"] == 4096 and "token" not in answers[-2]
    token = answers[-1]["token"]
    assert len((await mgr.check_import(token, password))["new"]) == 1
    assert not mgr._receiving


async def test_upload_in_parts(mgr, net, monkeypatch):
    """A firmware upload in parts gets the same SHA-256 and manifest data as in one piece."""
    from helpers import firmware_zip

    monkeypatch.setattr(manager_transfer, "PART_MAX", 8192)
    await mgr.scan()
    data = firmware_zip({"name": "Plus1", "version": "1.3.0"}, size=30000)

    async def stage(chunks_, length, total, offset, transfer):
        return await mgr.stage_upload_part(chunks_, "fw.zip", length, total, offset, transfer, "u")

    answers = await send_parts(stage, data, 8192)
    final = answers[-1]
    assert final["sha256"] == hashlib.sha256(data).hexdigest() and final["detected"]["version"] == "1.3.0"


async def test_parts_out_of_order_or_unknown(mgr, net, monkeypatch):
    """A part must name the transfer and continue exactly at the received size; any
    error drops the transfer and its temporary file."""
    monkeypatch.setattr(manager_transfer, "PART_MAX", 100)
    data = b"x" * 300
    first = await mgr.stage_import_part(chunks(data[:100]), 100, 300, 0, None)
    with pytest.raises(ShellyError, match="interrupted"):
        await mgr.stage_import_part(chunks(data[100:200]), 100, 300, 100, "0" * 32)
    with pytest.raises(ShellyError, match="interrupted"):
        await mgr.stage_import_part(chunks(data[100:200]), 100, 400, 100, first["transfer"])
    with pytest.raises(ShellyError, match="out of order"):
        await mgr.stage_import_part(chunks(data[200:]), 100, 300, 200, first["transfer"])
    assert not mgr._receiving and not any(n.startswith(manager_transfer.IMPORT_PREFIX) for n in os_listdir())
    with pytest.raises(ValueError, match="Invalid part"):
        await mgr.stage_import_part(chunks(b"x" * 101), 101, 300, 0, None)
    first = await mgr.stage_import_part(chunks(data[:100]), 100, 300, 0, None)
    monkeypatch.setattr(manager_transfer, "PART_TTL_S", -1)
    with pytest.raises(ShellyError, match="interrupted"):
        await mgr.stage_import_part(chunks(data[100:200]), 100, 300, 100, first["transfer"])
    assert not any(n.startswith(manager_transfer.IMPORT_PREFIX) for n in os_listdir())


async def test_incomplete_transfer_is_dropped_after_its_idle_time(mgr, net, monkeypatch):
    """A transfer that gets no further part is given up by itself with its temporary file;
    the time starts again with every part and does not run while one arrives."""
    monkeypatch.setattr(manager_transfer, "PART_MAX", 100)
    monkeypatch.setattr(manager_transfer, "PART_TTL_S", 0.15)
    data = b"x" * 300

    def files():
        return [n for n in os_listdir() if n.startswith(manager_transfer.IMPORT_PREFIX)]

    async def slowly():
        await asyncio.sleep(0.25)  # longer than the idle time: the part is still arriving
        yield data[100:200]

    first = await mgr.stage_import_part(chunks(data[:100]), 100, 300, 0, None)
    second = await mgr.stage_import_part(slowly(), 100, 300, 100, first["transfer"])
    assert second["received"] == 200 and len(files()) == 1
    await asyncio.sleep(0.3)
    assert not mgr._receiving and not files()
    with pytest.raises(ShellyError, match="interrupted"):
        await mgr.stage_import_part(chunks(data[200:]), 100, 300, 200, first["transfer"])
    # The timer of a replaced transfer leaves the new one alone
    await mgr.stage_import_part(chunks(data[:100]), 100, 300, 0, None)
    old = mgr._receiving["import"]
    await mgr.stage_import_part(chunks(data[:100]), 100, 300, 0, None)
    assert "timer" not in old
    mgr._drop_idle("import", old)
    assert mgr._receiving["import"] is not old and len(files()) == 1
    mgr._drop_receiving("import")


@pytest.mark.parametrize(("version", "valid"), [
    ("1.4.4", True), ("1.5.0-beta2", True), ("20230913-112003/v1.14.0-gcb84623", True), ("v1.14.0", True),
    ("20200812-090850/v1.8.0@8acf41b0", True),
    ("", False), ("newest", False), ("1.4", False), ("1.4.4\n", False), ("1.4.4 <b>", False), (" 1.4.4", False),
    ("1.4.4" + "0" * 60, False), (144, False), (None, False),
])  # fmt: skip
def test_version_of_an_imported_entry_has_the_form_of_a_version(version, valid):
    """The import refuses an entry whose version is no Shelly version name."""
    raw = {"path": "Gen2+/Plus1/x.zip", "sha256": "a" * 64, "size": 5000, "type": "Plus1", "gen": 2,
           "version": version, "source": "download"}
    if valid:
        assert store_transfer._clean_entry(raw)["version"] == version
        return
    with pytest.raises(TransferError, match="^Damaged manifest: invalid version$"):
        store_transfer._clean_entry(raw)


async def test_no_check_starts_while_an_import_writes_its_files(mgr, net):
    """The store must not change during a check – so no check may start while an
    import is storing its files."""
    mgr._import_storing = True
    for args in (("all",), ("device", A)):
        with pytest.raises(ShellyError, match="Import in progress"):
            mgr.reserve_check(*args)
    mgr._import_storing = False
    mgr.reserve_check("all")


async def test_import_releases_the_check_block(mgr, net):
    """After an import – successful or refused – checks can start again."""
    store(mgr, "Plus1", "1.3.0")
    data, password = await export_bytes(mgr)
    forget_store(mgr)
    token = (await stage_import(mgr, chunks(data), len(data)))["token"]
    with pytest.raises(ShellyError, match="not been checked"):
        await mgr.confirm_import(token)
    assert mgr._import_storing is False
    await mgr.check_import(token, password)
    assert (await mgr.confirm_import(token))["stored"] == 1 and mgr._import_storing is False


async def test_export_is_refused_where_the_dialog_can_show_it(mgr, net, monkeypatch):
    """Too little free disk space is reported when the export is prepared; the
    answer names how long the download stays possible."""
    store(mgr, "Plus1", "1.3.0")
    prepared = await mgr.prepare_export()
    assert prepared["expires_in"] == manager_transfer.EXPORT_TTL_S
    monkeypatch.setattr(mgr, "_free_space", lambda: 0)
    with pytest.raises(ShellyError, match="Not enough free disk space"):
        await mgr.prepare_export()


async def test_first_start_notification_is_retried_until_accepted(mgr, net):
    """A notification Home Assistant did not accept does not count as sent."""
    mgr.first_start_open = True
    accepted = []

    async def notify(*_args):
        accepted.append(len(accepted) > 0)
        return accepted[-1]

    mgr.notify = notify
    await mgr.announce_first_start()
    assert mgr.first_start_notified is False
    await mgr.announce_first_start()
    assert mgr.first_start_notified is True
    await mgr.announce_first_start()
    assert len(accepted) == 2


# ---------------------------------------------------------------- Status of the export download


async def export_status(client, token):
    """Answer of the status route of the store export of token (its dialog polls it)."""
    r = await client.get(f"/api/firmware/export/{token}/status")
    assert r.status == 200 and r.headers["Cache-Control"] == "no-store" and r.content_type == "application/json"
    return await r.json()


async def settled_status(client, token):
    """Status of the store export of token once its state is no longer "building"/"sending" (the end is
    written just after the last byte is read): polled in steps of 20 ms for at most 2 s."""
    answer = await export_status(client, token)
    for _ in range(100):
        if answer["state"] not in ("building", "sending"):
            break
        await asyncio.sleep(0.02)
        answer = await export_status(client, token)
    return answer


async def prepare_http(client):
    """Step 1 of a store export through the API; returns the answer (token, password, …)."""
    r = await client.post("/api/firmware/export", json={}, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 200, await r.text()
    return await r.json()


EXPIRED = {"state": "failed", "message": manager_transfer.EXPORT_EXPIRED}


async def test_export_status_follows_the_download(client, mgr, net, monkeypatch):
    """Export dialog, status route: waiting after the preparation, done after the download (a
    second request with the used token – no time after a complete transfer here – is refused and
    leaves it); a replaced, unknown or ended token answers the expired text; GET only, the form of
    the token as the download route."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    store(mgr, "Plus1", "1.3.0")
    prepared = await prepare_http(client)
    token = prepared["token"]
    assert await export_status(client, token) == {"state": "waiting", "message": ""}
    assert await export_status(client, "0" * 32) == EXPIRED  # never prepared
    assert (await client.get("/api/firmware/export/zz/status")).status == 404
    assert (await client.head(f"/api/firmware/export/{token}/status")).status == 405
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 200 and len(await r.read()) > 0
    assert await settled_status(client, token) == {"state": "done", "message": ""}
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409  # used up
    assert await export_status(client, token) == {"state": "done", "message": ""}  # the refusal is not its end
    first, second = (await prepare_http(client))["token"], (await prepare_http(client))["token"]
    assert await export_status(client, first) == EXPIRED  # replaced by the export of another tab
    assert (await client.get(f"/api/firmware/export/{first}")).status == 409
    assert await export_status(client, second) == {"state": "waiting", "message": ""}  # the refusal left it
    assert web_base.STATUS_TTL_S == 120
    monkeypatch.setattr(web_base, "STATUS_TTL_S", 0)
    assert (await client.get(f"/api/firmware/export/{second}")).status == 200
    assert await settled_status(client, second) == EXPIRED  # its end is kept STATUS_TTL_S only


async def test_export_status_names_why_the_export_failed(client, mgr, net, monkeypatch):
    """Export dialog: a refused export answers its reason, an unexpected error of the build
    (here a real one: the target folder is missing) the hint to the app log, never a path."""
    store(mgr, "Plus1", "1.3.0")
    token = (await prepare_http(client))["token"]
    free_space = type(mgr)._free_space
    monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 0)
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409
    assert await export_status(client, token) == {"state": "failed", "message": manager_transfer.EXPORT_NO_SPACE}
    monkeypatch.setattr(type(mgr), "_free_space", free_space)
    monkeypatch.setattr(manager_transfer, "EXPORT_PREFIX", "missing-folder/export-")
    token = (await prepare_http(client))["token"]
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 500 and "missing-folder" not in await r.text()
    assert await export_status(client, token) == {"state": "failed", "message": web_base.EXPORT_FAILED}


async def test_export_requests_of_one_token_at_the_same_time(client, mgr, net, monkeypatch):
    """Export dialog: a second request with the token while the first is still built (a browser
    that hands the link to a download manager) gets its own complete file; the status is done as
    soon as one of them was sent, a request after that (no time after a complete transfer here) is
    refused without changing it, and an
    export prepared in another tab replaces only a download that has not started: the old dialog
    of a replaced one answers expired, the started one keeps its outcome and its running request
    still ends with the whole file."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    store(mgr, "Plus1", "1.3.0")
    built, release = asyncio.Event(), asyncio.Event()
    build = mgr.build_export

    async def held(token, app_version):
        result = await build(token, app_version)  # the file of this request is written
        if not built.is_set():  # the first request waits
            built.set()
            await release.wait()
        return result

    mgr.build_export = held
    prepared = await prepare_http(client)
    token = prepared["token"]
    first = asyncio.create_task(client.get(f"/api/firmware/export/{token}"))
    async with asyncio.timeout(10):
        await built.wait()
    assert await export_status(client, token) == {"state": "building", "message": ""}
    r = await client.get(f"/api/firmware/export/{token}")
    second = await r.read()
    assert r.status == 200 and len(second) > 0
    done = {"state": "done", "message": ""}
    assert await settled_status(client, token) == done  # one request sent it, the first still runs
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409  # sent completely: used up
    assert await export_status(client, token) == done  # the refusal is not its end
    pending = (await prepare_http(client))["token"]
    other = (await prepare_http(client))["token"]  # another tab: replaces the export that waits
    assert await export_status(client, token) == done
    assert await export_status(client, pending) == EXPIRED
    release.set()
    r = await first
    data = await r.read()
    assert r.status == 200 and len(data) > 0
    assert await settled_status(client, token) == done
    assert await export_status(client, other) == {"state": "waiting", "message": ""}
    for content in (data, second):  # both complete exports, sealed with the password of the dialog
        staged = await stage(mgr, content)
        assert (await mgr.check_import(staged, prepared["password"]))["files"] == 1
        mgr.cancel_import(staged)


async def test_export_requests_of_one_token_build_one_after_the_other(client, mgr, net, monkeypatch):
    """Export dialog: two requests of one token at the same time build their files one after the
    other (the lock _export_build_lock), so the free-space check of the second counts the file the
    first has written (builds of a large store at the same time would each pass the check and fill the
    disk); the token is counted before the wait, and both get the whole export."""
    store(mgr, "Plus1", "1.3.0")
    token = (await prepare_http(client))["token"]
    release = threading.Event()
    builds = []  # builds started (in the worker thread)
    build = store_transfer.build_export

    def held(*args):
        builds.append(args[-1])
        if len(builds) == 1:  # the first build waits until the second request waits as well
            release.wait(10)
        return build(*args)

    checks = []  # export files on disk at each free-space check of a request
    free_space = type(mgr)._free_space

    def counted(self):
        checks.append(sum(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir()))
        return free_space(self)

    uses = []  # requests that took the token (Pending.use)
    use = mgr._export.use

    def used(given):
        uses.append(given)
        return use(given)

    monkeypatch.setattr(store_transfer, "build_export", held)
    monkeypatch.setattr(type(mgr), "_free_space", counted)
    monkeypatch.setattr(mgr._export, "use", used)
    url = f"/api/firmware/export/{token}"
    try:
        first = asyncio.create_task(client.get(url))
        async with asyncio.timeout(10):
            while not builds:
                await asyncio.sleep(0.02)
            second = asyncio.create_task(client.get(url))
            while len(uses) < 2:  # from use to the lock without a pause: the second request waits there now
                await asyncio.sleep(0.02)
        assert checks == [0] and len(builds) == 1  # no check and no build of the second before the first ends
    finally:
        release.set()
    async with asyncio.timeout(10):
        answers = await asyncio.gather(first, second)
        for r in answers:
            assert r.status == 200 and len(await r.read()) == int(r.headers["Content-Length"]) > 0
    assert checks == [0, 1]  # the second check saw the file of the first
    assert len(builds) == 2 and builds[0] != builds[1]
    async with asyncio.timeout(10):  # each request deletes its file once it has sent it
        while any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir()):
            await asyncio.sleep(0.02)


async def cancelled_request(client, mgr, token, state):
    """One request of the store export of token that the browser closes while its file is built (the
    server cancels the handler then); returns the status once it has left "building" (state: the end
    the request leaves behind). The build of mgr must wait until it is cancelled (held_forever)."""
    download = asyncio.create_task(client.get(f"/api/firmware/export/{token}"))
    async with asyncio.timeout(10):
        while (await export_status(client, token))["state"] != "building":
            await asyncio.sleep(0.02)
        download.cancel()  # the client closes the connection
        while (answer := await export_status(client, token))["state"] == "building":
            await asyncio.sleep(0.05)
    assert answer["state"] == state, answer
    return answer


def held_forever(mgr):
    """Let the store exports of mgr wait after their file is written until their request is cancelled."""
    build = mgr.build_export

    async def held(token, app_version):
        path, filename = await build(token, app_version)
        try:
            await asyncio.Event().wait()  # held until the handler is cancelled
        finally:
            path.unlink(missing_ok=True)
        return path, filename

    mgr.build_export = held


INTERRUPTED = {"state": "interrupted", "message": web_base.TRANSFER_INTERRUPTED}
BROKEN_OFF = {"state": "failed", "message": web_base.TRANSFER_INTERRUPTED}


async def test_export_cancelled_while_built(client, mgr, net):
    """Export dialog: a browser that closes the connection while the export is built (a server
    that cancels the handler then) leaves the status "interrupted" with "Transfer interrupted" (the
    token serves another request), not the hint to the app log, which logs no cancellation."""
    store(mgr, "Plus1", "1.3.0")
    held_forever(mgr)
    token = (await prepare_http(client))["token"]
    assert await cancelled_request(client, mgr, token, "interrupted") == INTERRUPTED
    assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())


async def test_export_requests_are_bounded(client, mgr, net, monkeypatch):
    """Export dialog: the token serves DOWNLOAD_REQUESTS requests – after the last one broke off the
    status is failed with "Transfer interrupted" and a further request is refused (409, expired text)
    without changing it; a token whose time ran out after a broken request ends the same way."""
    store(mgr, "Plus1", "1.3.0")
    held_forever(mgr)
    token = (await prepare_http(client))["token"]
    for _ in range(manager_core.DOWNLOAD_REQUESTS - 1):
        assert await cancelled_request(client, mgr, token, "interrupted") == INTERRUPTED
    assert await cancelled_request(client, mgr, token, "failed") == BROKEN_OFF
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 409 and await r.text() == manager_transfer.EXPORT_EXPIRED
    assert await export_status(client, token) == BROKEN_OFF
    monkeypatch.setattr(manager_transfer, "EXPORT_TTL_S", 0.5)
    token = (await prepare_http(client))["token"]
    assert await cancelled_request(client, mgr, token, "interrupted") == INTERRUPTED
    async with asyncio.timeout(10):  # no new request: once its time is up, the end is the broken transfer
        while (answer := await export_status(client, token)) == INTERRUPTED:
            await asyncio.sleep(0.05)
    assert answer == BROKEN_OFF
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409
    assert await export_status(client, token) == BROKEN_OFF


def test_download_status_keeps_a_few_ends(monkeypatch):
    """Status of downloads through a link: memory stays small – the ends of downloads are kept
    STATUS_ENDED at most (the oldest dropped first), only one prepared download waits, and a token
    gives DOWNLOAD_REQUESTS tickets at most, none once its file was sent (no time after a complete
    transfer here)."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    status = web_base.DownloadStatus("expired")
    tokens = [f"{n:032x}" for n in range(web_base.STATUS_ENDED + 2)]
    for token in tokens:
        status.prepared(token, 600)
        ticket = status.claim(token, web_base.DOWNLOAD_SENDING)
        status.update(token, ticket, web_base.DOWNLOAD_DONE)
        assert status.claim(token, web_base.DOWNLOAD_SENDING) is None
    assert [status.answer(t)["state"] for t in tokens] == ["failed"] * 2 + ["done"] * web_base.STATUS_ENDED
    status.prepared("a" * 32, 600)
    status.prepared("b" * 32, 600)
    assert status.answer("a" * 32) == {"state": "failed", "message": "expired"}
    assert status.claim("a" * 32, web_base.DOWNLOAD_BUILDING) is None
    tickets = [status.claim("b" * 32, web_base.DOWNLOAD_BUILDING) for _ in range(4)]
    assert None not in tickets[:3] and tickets[3] is None


def test_download_status_of_several_requests():
    """Status of a download through a link with several requests: sending while one sends, done as
    soon as one was sent (whatever the others do then), interrupted after a broken request while the
    token serves another one, and a request without a ticket writes nothing."""
    status, token = web_base.DownloadStatus("expired"), "c" * 32
    status.prepared(token, 600)
    first = status.claim(token, web_base.DOWNLOAD_BUILDING)
    status.update(token, first, web_base.DOWNLOAD_INTERRUPTED)
    assert status.answer(token) == INTERRUPTED
    second = status.claim(token, web_base.DOWNLOAD_BUILDING)
    third = status.claim(token, web_base.DOWNLOAD_BUILDING)
    status.update(token, second, web_base.DOWNLOAD_SENDING)
    assert status.answer(token) == {"state": "sending", "message": ""}
    status.update(token, first, web_base.DOWNLOAD_FAILED, "ignored")  # ended already: nothing changes
    status.update(token, second, web_base.DOWNLOAD_DONE)
    status.update(token, third, web_base.DOWNLOAD_FAILED, "Export failed")
    assert status.answer(token) == {"state": "done", "message": ""}
    status.prepared("d" * 32, 600)
    assert status.answer(token) == {"state": "done", "message": ""}  # a new prepare leaves an end


def test_download_status_after_a_complete_transfer(monkeypatch):
    """Status of a download through a link sent completely: its token gives tickets DOWNLOAD_GRACE_S
    more (DOWNLOAD_REQUESTS at most in all) and the download stays done whatever those requests do
    (broken off, failed); once that time is over it gives none."""
    status, token, done = web_base.DownloadStatus("expired"), "e" * 32, {"state": "done", "message": ""}
    status.prepared(token, 600)
    status.update(token, status.claim(token, web_base.DOWNLOAD_SENDING), web_base.DOWNLOAD_DONE)
    second = status.claim(token, web_base.DOWNLOAD_SENDING)
    assert second is not None and status.answer(token) == done
    status.update(token, second, web_base.DOWNLOAD_INTERRUPTED)
    assert status.answer(token) == done
    third = status.claim(token, web_base.DOWNLOAD_BUILDING)
    status.update(token, third, web_base.DOWNLOAD_FAILED, "Export failed")
    assert status.answer(token) == done and status.claim(token, web_base.DOWNLOAD_SENDING) is None
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)  # the time after the complete transfer is over
    token = "f" * 32
    status.prepared(token, 600)
    status.update(token, status.claim(token, web_base.DOWNLOAD_SENDING), web_base.DOWNLOAD_DONE)
    assert status.claim(token, web_base.DOWNLOAD_SENDING) is None and status.answer(token) == done


@pytest.mark.parametrize("server", [AppServer, TestServer], ids=["write-fails", "handler-cancelled"])
async def test_export_broken_off_while_sending(mgr, net, server):
    """Export dialog: a browser that breaks the transfer off (connection closed in the middle
    of a file far larger than the socket buffers) leaves the status "interrupted" with "Transfer
    interrupted" (the token serves another request), whether the next write fails (as in the
    app) or the server cancels the handler; the temporary file is deleted."""
    store(mgr, "Plus1", "1.3.0", content=os.urandom(32 * 1024 * 1024))
    async with TestClient(server(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as client:
        page = await (await client.get("/")).text()
        client.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
        token = (await prepare_http(client))["token"]
        r = await client.get(f"/api/firmware/export/{token}")
        assert r.status == 200 and len(await r.content.readexactly(4096)) == 4096
        assert (await export_status(client, token))["state"] == "sending"
        r.close()  # the connection is closed with most of the file unread
        async with asyncio.timeout(10):
            while (answer := await export_status(client, token))["state"] == "sending":
                await asyncio.sleep(0.05)
        assert answer == INTERRUPTED
        assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())


async def test_export_reset_while_the_writer_waits(mgr, net, caplog):
    """Export dialog (store and backup export, both sent by web_base.send_export), the Home Assistant
    app on Android: its WebView reads the head of the answer and resets the connection (RST) while the
    server waits for room in its full send buffer – aiohttp then ends the wait with a plain
    ConnectionError("Connection lost") –, which leaves the status "interrupted" with an info line (the
    link serves another request) and no unexpected error in the app log and deletes the temporary file;
    the download manager asks for the link again and gets the whole export (it opens with the password
    of the dialog): done; a further request within DOWNLOAD_GRACE_S that is reset as well leaves it done
    and logs a warning (the last request the link serves), and a request after that is refused
    (DOWNLOAD_REQUESTS used up). Real transport with a raw socket client, handlers not cancelled
    (as in main.start_site)."""
    store(mgr, "Plus1", "1.3.0", content=os.urandom(16 * 1024 * 1024))
    caplog.set_level("INFO", logger="sfm.ui")
    broken = "Export download broken off by the browser"
    async with TestClient(AppServer(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as client:
        page = await (await client.get("/")).text()
        client.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
        prepared = await prepare_http(client)
        token = prepared["token"]
        head = await reset_after_head(client, f"/api/firmware/export/{token}")
        assert head.startswith(b"HTTP/1.1 200 ")
        async with asyncio.timeout(10):
            while (answer := await export_status(client, token))["state"] == "sending":
                await asyncio.sleep(0.05)
        assert answer == INTERRUPTED
        assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())
        r = await client.get(f"/api/firmware/export/{token}")  # the download manager
        data = await r.read()
        assert r.status == 200 and len(data) == int(r.headers["Content-Length"])
        assert await settled_status(client, token) == {"state": "done", "message": ""}
        head = await reset_after_head(client, f"/api/firmware/export/{token}")  # within DOWNLOAD_GRACE_S
        assert head.startswith(b"HTTP/1.1 200 ")
        async with asyncio.timeout(10):  # that request has ended once its line is logged
            while sum(r.getMessage() == broken for r in caplog.records) < 2:
                await asyncio.sleep(0.05)
        assert await export_status(client, token) == {"state": "done", "message": ""}  # not interrupted
        r = await client.get(f"/api/firmware/export/{token}")
        assert r.status == 409 and await r.text() == manager_transfer.EXPORT_EXPIRED
        assert await export_status(client, token) == {"state": "done", "message": ""}
    assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())
    records = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "sfm.ui" and r.levelno >= 20]
    assert [r for r in records if r[1] == broken] == [("INFO", broken), ("WARNING", broken)], caplog.text
    assert not [r for r in records if r[0] in ("WARNING", "ERROR") and r[1] != broken], caplog.text
    forget_store(mgr)
    staged = (await send_parts(mgr.stage_import_part, data, manager_transfer.PART_MAX))[-1]["token"]
    assert [e["version"] for e in (await mgr.check_import(staged, prepared["password"]))["new"]] == ["1.3.0"]


async def test_export_served_again_shortly_after_a_complete_transfer(client, mgr, net, monkeypatch):
    """Export dialog, Home Assistant's Ingress proxy (it reads an answer of up to about 4 MB completely
    before it passes it on, so the request the WebView of its Android app broke off arrives complete):
    after a complete transfer of a small export the token serves its remaining requests
    DOWNLOAD_GRACE_S more – each gets its own complete export (it opens with the password of the
    dialog), the status stays done, one export is logged –, DOWNLOAD_REQUESTS at most; once that time
    is over a request is refused with the expired text. Real transport."""
    store(mgr, "Plus1", "1.3.0")
    done = {"state": "done", "message": ""}
    prepared = await prepare_http(client)
    token = prepared["token"]
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 200 and len(await r.read()) > 0
    assert await settled_status(client, token) == done
    for _ in range(manager_core.DOWNLOAD_REQUESTS - 1):  # the download manager, within DOWNLOAD_GRACE_S
        r = await client.get(f"/api/firmware/export/{token}")
        data = await r.read()
        assert r.status == 200 and len(data) == int(r.headers["Content-Length"])
        assert await settled_status(client, token) == done
        staged = await stage(mgr, data)
        assert (await mgr.check_import(staged, prepared["password"]))["files"] == 1
        mgr.cancel_import(staged)
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 409 and await r.text() == manager_transfer.EXPORT_EXPIRED  # its requests used up
    assert await export_status(client, token) == done
    assert len([e for e in mgr.events.list() if e["kind"] == "export"]) == 1
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0.2)
    token = (await prepare_http(client))["token"]
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 200 and len(await r.read()) > 0
    assert await settled_status(client, token) == done
    async with asyncio.timeout(10):  # the time after the complete transfer is over: the token is dropped
        while mgr._export.payload is not None:
            await asyncio.sleep(0.05)
    r = await client.get(f"/api/firmware/export/{token}")
    assert r.status == 409 and await r.text() == manager_transfer.EXPORT_EXPIRED
    assert await export_status(client, token) == done
