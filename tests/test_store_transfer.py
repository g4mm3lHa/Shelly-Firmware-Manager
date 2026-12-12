"""Firmware store export/import: seal and password, unchanged files, re-packed
archives, new / already stored / conflicting entries, limits, first-start question.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet); no network is used."""

import asyncio
import hashlib
import io
import json
import os
import re
import socket
import struct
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
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from conftest import OPTIONS, A
from helpers import chunks, stage_import, store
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


async def test_export_token_is_single_use_and_expires(mgr, net, monkeypatch):
    """The download works once; an expired or unknown token is refused (and leaves the
    prepared export); an empty store has nothing to export."""
    with pytest.raises(ShellyError, match="empty"):
        await mgr.prepare_export()
    store(mgr, "Plus1", "1.3.0")
    prepared = await mgr.prepare_export()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_export("0" * 32, "3.4.0")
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
    second request with the used token is refused and leaves it); a replaced, unknown or ended
    token answers the expired text; GET only, the form of the token as the download route."""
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
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409  # single use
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


async def test_export_status_belongs_to_the_started_download(client, mgr, net):
    """Export dialog: while an export is built, a second request with its token (a browser or
    download manager that fetches the link again) is refused without changing its status, and
    an export prepared in another tab replaces only a download that has not started: the
    started one goes building -> done, the old dialog of a replaced one answers expired."""
    store(mgr, "Plus1", "1.3.0")
    built, release = asyncio.Event(), asyncio.Event()
    build = mgr.build_export

    async def held(token, app_version):
        result = await build(token, app_version)  # the token is taken, the file written
        built.set()
        await release.wait()
        return result

    mgr.build_export = held
    token = (await prepare_http(client))["token"]
    download = asyncio.create_task(client.get(f"/api/firmware/export/{token}"))
    async with asyncio.timeout(10):
        await built.wait()
    building = {"state": "building", "message": ""}
    assert await export_status(client, token) == building
    assert (await client.get(f"/api/firmware/export/{token}")).status == 409
    assert await export_status(client, token) == building  # the refused second request left it
    pending = (await prepare_http(client))["token"]
    other = (await prepare_http(client))["token"]  # another tab: replaces the export that waits
    assert await export_status(client, token) == building
    assert await export_status(client, pending) == EXPIRED
    release.set()
    r = await download
    assert r.status == 200 and len(await r.read()) > 0
    async with asyncio.timeout(10):  # the handler ends just after the last byte reached the client
        while (answer := await export_status(client, token))["state"] == "sending":
            await asyncio.sleep(0.05)
    assert answer == {"state": "done", "message": ""}
    assert await export_status(client, other) == {"state": "waiting", "message": ""}


async def test_export_cancelled_while_built(client, mgr, net):
    """Export dialog: a browser that closes the connection while the export is built (a server
    that cancels the handler then) ends the status as "Transfer interrupted", not with the hint
    to the app log, which logs no cancellation."""
    store(mgr, "Plus1", "1.3.0")
    built = asyncio.Event()
    build = mgr.build_export

    async def held(token, app_version):
        path, filename = await build(token, app_version)
        built.set()
        try:
            await asyncio.Event().wait()  # held until the handler is cancelled
        finally:
            path.unlink(missing_ok=True)
        return path, filename

    mgr.build_export = held
    token = (await prepare_http(client))["token"]
    download = asyncio.create_task(client.get(f"/api/firmware/export/{token}"))
    async with asyncio.timeout(10):
        await built.wait()
        download.cancel()  # the client closes the connection
        while (answer := await export_status(client, token))["state"] == "building":
            await asyncio.sleep(0.05)
    assert answer == {"state": "failed", "message": web_base.TRANSFER_INTERRUPTED}


def test_download_status_keeps_a_few_ends():
    """Status of downloads through a link: memory stays small – the ends of downloads are kept
    STATUS_ENDED at most (the oldest dropped first), and only one prepared download waits."""
    status = web_base.DownloadStatus("expired")
    tokens = [f"{n:032x}" for n in range(web_base.STATUS_ENDED + 2)]
    for token in tokens:
        status.prepared(token, 600)
        assert status.claim(token, web_base.DOWNLOAD_SENDING) and not status.claim(token, web_base.DOWNLOAD_SENDING)
        status.update(token, web_base.DOWNLOAD_DONE)
    assert [status.answer(t)["state"] for t in tokens] == ["failed"] * 2 + ["done"] * web_base.STATUS_ENDED
    status.prepared("a" * 32, 600)
    status.prepared("b" * 32, 600)
    assert status.answer("a" * 32) == {"state": "failed", "message": "expired"}
    assert not status.claim("a" * 32, web_base.DOWNLOAD_BUILDING)


class AppServer(TestServer):
    """Test server whose handlers run on when the client goes away, as in main.start_site
    (the default test server cancels them instead)."""

    async def _make_runner(self, **kwargs):
        return web.AppRunner(self.app, **{**kwargs, "handler_cancellation": False})


@pytest.mark.parametrize("server", [AppServer, TestServer], ids=["write-fails", "handler-cancelled"])
async def test_export_broken_off_while_sending(mgr, net, server):
    """Export dialog: a browser that breaks the transfer off (connection closed in the middle
    of a file far larger than the socket buffers) ends the status as "Transfer interrupted",
    whether the next write fails (as in the app) or the server cancels the handler; the
    temporary file is deleted."""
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
        assert answer == {"state": "failed", "message": web_base.TRANSFER_INTERRUPTED}
        assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())


async def test_export_reset_while_the_writer_waits(mgr, net, caplog):
    """Export dialog (store and backup export, both sent by web_base.send_export): a browser whose
    connection is reset (RST) while the server waits for room in its full send buffer – aiohttp then
    ends the wait with a plain ConnectionError("Connection lost") – ends the status as "Transfer
    interrupted" with one warning and no unexpected error in the app log; the temporary file is
    deleted. Real transport with a raw socket client, handlers not cancelled (as in main.start_site)."""
    store(mgr, "Plus1", "1.3.0", content=os.urandom(16 * 1024 * 1024))
    caplog.set_level("WARNING", logger="sfm.ui")
    loop = asyncio.get_running_loop()
    async with TestClient(AppServer(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as client:
        page = await (await client.get("/")).text()
        client.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
        token = (await prepare_http(client))["token"]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)  # the server's writer pauses soon
            sock.setblocking(False)
            async with asyncio.timeout(10):
                await loop.sock_connect(sock, (client.host, client.port))
                request = f"GET /api/firmware/export/{token} HTTP/1.1\r\nHost: {client.host}\r\n\r\n"
                await loop.sock_sendall(sock, request.encode())
                head = b""
                while b"\r\n\r\n" not in head:  # the response head only, the file stays unread
                    head += await loop.sock_recv(sock, 1024) or pytest.fail("connection closed")
                assert head.startswith(b"HTTP/1.1 200 ")
                while not any(c.writing_paused for c in client.server.runner.server.connections):
                    await asyncio.sleep(0.02)  # the handler waits in drain()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close sends RST
        async with asyncio.timeout(10):
            while (answer := await export_status(client, token))["state"] == "sending":
                await asyncio.sleep(0.05)
    assert answer == {"state": "failed", "message": web_base.TRANSFER_INTERRUPTED}
    assert not any(n.startswith(manager_transfer.EXPORT_PREFIX) for n in os_listdir())
    records = [r for r in caplog.records if r.name == "sfm.ui"]
    assert [r.getMessage() for r in records] == ["Export download broken off by the browser"], caplog.text
