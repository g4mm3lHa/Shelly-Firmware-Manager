"""Backups of device settings: the encrypted files (backup_store), reading, comparing
and restoring on the device side (shelly_backup), the manager layer (manager_backups)
with installation, schedules, download, import, backup export and import (also of the
combined store exports of earlier versions), and the API.

No connection is opened: the Shellys are in-memory fakes (FakeShelly, FakeGen1)."""

import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

import backup_store
import data_paths
import helpers
import manager_backups
import manager_core
import manager_installs
import manager_transfer
import pytest
import shelly
import shelly_backup
import store_transfer
import web_base
import web_ui
from aiohttp.test_utils import TestClient, TestServer
from backup_store import BackupError, BackupStore
from conftest import A, B, C
from fake_shelly import SCRIPT, FakeGen1, FakeShelly
from helpers import chunks, make_manager, stage_import, web_client
from shelly import AuthError, CertificateChangedError, ShellyError


def target_of(device, gen=2):
    """A shelly_backup.Target whose requests go to the fake device."""
    return shelly_backup.Target(None, gen, "http://192.168.1.10", None)


@pytest.fixture
def shellys(monkeypatch):
    """Fake Shellys by origin; the device requests of shelly_backup go to them."""
    devices = {}

    async def rpc(_session, origin, method, params=None, _auth=None):
        return await devices[origin].rpc(method, params)

    async def get(_session, origin, path, _auth=None, params=None):
        device = devices[origin]
        if path == "/shelly":
            if device.down:
                raise TimeoutError()
            return {}
        return await device.get(path, params)

    async def restart(_session, _gen, origin, _auth=None):
        devices[origin].restart()

    monkeypatch.setattr(shelly, "device_rpc", rpc)
    monkeypatch.setattr(shelly, "device_get", get)
    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "RESTART_WAIT_S", 0.2)
    return devices


@pytest.fixture
def one(shellys):
    """One Gen2+ fake at the address of the targets."""
    shellys["http://192.168.1.10"] = FakeShelly()
    return shellys["http://192.168.1.10"]


@pytest.fixture
async def backed(mgr, net, shellys):
    """A checked manager whose three devices are fake Shellys."""
    for device_id, (_name, ip, _v, _o) in net.devices.items():
        shellys[f"http://{ip}"] = FakeShelly("AABBCC00000" + device_id[-1].upper())
    await mgr.scan()
    return mgr


def manager_with(net, shellys, **options):
    """A manager with other options (like the fixture mgr) whose devices are fake Shellys."""
    m = make_manager(net, **options)

    async def registry():
        await asyncio.sleep(0)
        return net.registry()

    m._registry = registry
    m.changelogs.refresh = net.refresh
    for device_id, (_name, ip, _v, _o) in net.devices.items():
        shellys[f"http://{ip}"] = FakeShelly("AABBCC00000" + device_id[-1].upper())
    return m


def fake(shellys, net, device_id):
    return shellys[f"http://{net.devices[device_id][1]}"]


def backup_events(mgr, event=None):
    return [e for e in mgr.events.entries if e["kind"] == "backup" and (event is None or e["event"] == event)]


# ---------------------------------------------------------------- Files and list (backup_store)

META = {
    "id": "0123456789abcdef",
    "mac": "aa:bb:cc:00:00:0a",
    "gen": 2,
    "at": 1_800_000_000,
    "reason": "manual",
    "device": "Kitchen",
    "model": "SNSW-001X16EU",
    "fw": "1.4.0",
    "parts": {"scripts": 2, "nonsense": 9},
    "digest": "d" * 64,
    "extra": "dropped",
}


def test_sealed_file_roundtrip_and_refusals():
    """A file opens only with its key and unchanged; the content is not readable in it."""
    key = bytes(range(32))
    blob = backup_store.seal(key, {"mac": "AABBCC00000A"}, {"config": {"wifi": {"ssid": "Home-Network"}}})
    assert blob.startswith(backup_store.MAGIC) and b"Home-Network" not in blob and b"ssid" not in blob
    assert backup_store.open_sealed(key, blob, "wrong") == (
        {"mac": "AABBCC00000A"},
        {"config": {"wifi": {"ssid": "Home-Network"}}},
    )
    with pytest.raises(BackupError, match="wrong"):
        backup_store.open_sealed(bytes(32), blob, "wrong")
    for place in (-40, -1, 12):  # ciphertext, tag, header: any change is refused
        changed = bytearray(blob)
        changed[place] ^= 1
        with pytest.raises(BackupError):
            backup_store.open_sealed(key, bytes(changed), "wrong")
    for bad in (
        b"",
        b"PK\x03\x04" + bytes(100),
        backup_store.MAGIC + (9999).to_bytes(4, "big") + bytes(100),
        bytes(backup_store.MAX_FILE + 1),
    ):
        with pytest.raises(BackupError):
            backup_store.read_header(bad)
    other_version = blob.replace(b'"format_version":1', b'"format_version":2')
    with pytest.raises(BackupError, match="not supported"):
        backup_store.read_header(other_version)
    with pytest.raises(BackupError, match="not downloaded with a password"):
        backup_store.password_salt(backup_store.read_header(blob)[0])


def unmarked_seal(key, meta, data):
    """Content sealed as before the header named a purpose (no field "purpose")."""
    nonce = secrets.token_bytes(backup_store.NONCE_BYTES)
    header = {"format": backup_store.FORMAT, "format_version": backup_store.FORMAT_VERSION, "nonce": nonce.hex()}
    head = json.dumps(header).encode()
    enc_key, mac_key = backup_store._subkeys(key, nonce)
    payload = zlib.compress(json.dumps({"meta": meta, "data": data}).encode())
    body = backup_store.MAGIC + len(head).to_bytes(4, "big") + head + backup_store._crypt(enc_key, nonce, payload)
    return body + hmac.new(mac_key, body, hashlib.sha256).digest()


def test_the_seal_names_its_purpose():
    """Key of the app: every seal names its purpose in the header (covered by the tag), and
    content of one purpose never opens as another; seals stored before the header named a
    purpose open as a backup, a backup key or a default-config password, never as a device
    password."""
    key = bytes(range(32))
    blob = backup_store.seal(key, {"id": "a"}, {"key": "k"}, purpose=backup_store.PURPOSE_BACKUP_KEY)
    assert backup_store.read_header(blob)[0]["purpose"] == "backup key"
    assert backup_store.open_sealed(key, blob, "wrong", backup_store.PURPOSE_BACKUP_KEY)[1] == {"key": "k"}
    for other in (backup_store.PURPOSE_BACKUP, backup_store.PURPOSE_DEVICE_PASSWORD):
        with pytest.raises(BackupError, match="wrong"):
            backup_store.open_sealed(key, blob, "wrong", other)
    changed = blob.replace(b'"purpose":"backup key"', b'"purpose":"backup-key"')
    with pytest.raises(BackupError, match="wrong"):  # the header is covered by the tag
        backup_store.open_sealed(key, changed, "wrong", backup_store.PURPOSE_BACKUP_KEY)
    assert backup_store.read_header(backup_store.seal(key, {}, {}))[0]["purpose"] == "backup"
    old = unmarked_seal(key, {"id": "a"}, {"x": 1})
    for purpose in backup_store.UNMARKED_PURPOSES:
        assert backup_store.open_sealed(key, old, "wrong", purpose) == ({"id": "a"}, {"x": 1})
    with pytest.raises(BackupError, match="wrong"):
        backup_store.open_sealed(key, old, "wrong", backup_store.PURPOSE_DEVICE_PASSWORD)


def test_content_too_large_to_open_is_never_stored(tmp_path):
    """A backup whose content is larger than a file may unpack to is refused before it is
    stored, even if it compresses below the file limit (it could never be opened)."""
    store = BackupStore(tmp_path / "b")
    big = {"config": {"sys": {"note": "a" * (backup_store.MAX_PAYLOAD + 1)}}}
    with pytest.raises(BackupError, match="too large for a backup"):
        store.add(dict(META), big)
    assert store.entries == [] and not list((tmp_path / "b").glob("*.sfmb"))
    assert not (tmp_path / "b" / backup_store.INDEX).exists()  # nothing listed either
    fits = {"config": {"sys": {"note": "a" * (backup_store.MAX_PAYLOAD - 1000)}}}
    entry = store.add(dict(META), fits)
    assert entry["size"] < backup_store.MAX_FILE and store.load(META["id"])[1] == fits


def test_meta_is_reduced_to_known_fields():
    clean = backup_store.clean_meta(dict(META))
    assert clean["mac"] == "AABBCC00000A" and "extra" not in clean
    assert clean["parts"] == {"settings": True, "scripts": 2, "schedules": 0, "webhooks": 0}
    gen1 = backup_store.clean_meta({**META, "gen": 1, "parts": {"actions": 3, "partial": True}, "reason": "x"})
    assert gen1["parts"] == {"settings": True, "actions": 3, "partial": True} and gen1["reason"] == "manual"
    for bad in ({"mac": "nope"}, {"at": "now"}, {"gen": 0}):
        with pytest.raises(BackupError):
            backup_store.clean_meta({**META, **bad})
    # Labels reach log lines and the activity log: no line breaks or bidi controls
    labels = backup_store.clean_meta({**META, "device": "Kitchen\nFAKE", "model": "M\u202eX", "note": "a\r\nb"})
    assert (labels["device"], labels["model"], labels["note"]) == ("KitchenFAKE", "MX", "ab")


def test_imported_meta_gets_its_digest_from_the_content():
    """A file from outside cannot claim "unchanged" (digest of its own) or stay the
    newest backup for good (a time in the future)."""
    data = {"config": {"switch:0": {"name": "x"}}}
    past = {**META, "at": 1_700_000_000}
    clean = backup_store.clean_imported(past, data)
    assert clean["digest"] == shelly_backup.digest(2, data) != META["digest"]
    with pytest.raises(BackupError, match="future"):
        backup_store.clean_imported({**META, "at": int(time.time()) + 2 * backup_store.MAX_AHEAD_S}, data)
    with pytest.raises(BackupError, match="incomplete"):
        backup_store.clean_imported(past, {"scripts": ["not an object"]})


async def test_import_checks_digest_and_time_of_the_file(backed):
    """Both import ways use the digest of the content and refuse a future time."""
    mgr = backed
    salt = bytes(16)
    key = backup_store.derive_key("ABCD-EFGH", salt)
    data = {"config": {"switch:0": {"name": "x"}}}
    forged = backup_store.seal(key, {**META, "at": 1_700_000_000}, data, backup_store.password_header(salt))
    staged = await mgr.stage_backup_import(A, chunks(forged), len(forged))
    await mgr.check_backup_import(staged["token"], "ABCD-EFGH")
    entry = mgr.confirm_backup_import(staged["token"], "alice")
    assert mgr.backups.get(entry["id"])["digest"] == shelly_backup.digest(2, data)
    late = backup_store.seal(
        key, {**META, "id": "e" * 16, "at": int(time.time()) + 3 * 86400}, data, backup_store.password_header(salt)
    )
    staged = await mgr.stage_backup_import(A, chunks(late), len(late))
    with pytest.raises(BackupError, match="future"):
        await mgr.check_backup_import(staged["token"], "ABCD-EFGH")


def test_store_keeps_lists_and_prunes(tmp_path):
    """Files are private and encrypted; the newest N that are not kept stay; the list
    survives a restart and is built again from the files if it is lost."""
    store = BackupStore(tmp_path / "b")
    for n in range(5):
        store.add({**META, "id": f"{n:016x}", "at": META["at"] + n}, {"config": {"n": n}})
    assert [e["at"] - META["at"] for e in store.of("AA-BB-CC-00-00-0A")] == [4, 3, 2, 1, 0]
    assert (tmp_path / "b" / "key").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "b" / f"{0:016x}.sfmb").stat().st_mode & 0o777 == 0o600
    store.set_kept(f"{0:016x}", True)
    removed = store.prune("AABBCC00000A", 2)
    assert sorted(e["at"] - META["at"] for e in removed) == [1, 2]
    assert [e["at"] - META["at"] for e in store.entries] == [4, 3, 0] and store.totals()["count"] == 3
    assert not (tmp_path / "b" / f"{1:016x}.sfmb").exists()
    with pytest.raises(BackupError, match="stored already"):
        store.add({**META, "id": f"{4:016x}"}, {})
    again = BackupStore(tmp_path / "b")
    assert again.entries == store.entries and again.load(f"{4:016x}")[1] == {"config": {"n": 4}}
    (tmp_path / "b" / "index.json").write_text("{broken")
    rebuilt = BackupStore(tmp_path / "b")
    assert [e["id"] for e in rebuilt.entries] == [e["id"] for e in store.entries]
    assert not any(e["kept"] for e in rebuilt.entries)  # the marks lived in the list only
    assert rebuilt.known({"id": "f" * 16, "mac": "AABBCC00000A", "at": META["at"] + 4, "digest": "d" * 64})
    assert not rebuilt.known({"id": "f" * 16, "mac": "AABBCC00000A", "at": 1, "digest": "d" * 64})
    with pytest.raises(BackupError):
        rebuilt.load("../../etc/passwd")


def test_many_backups_are_listed_with_one_write_of_the_list(tmp_path):
    """The store import writes the files first (worker thread), then lists all of them
    and writes the index once; an ID that is listed by then is skipped."""
    store = BackupStore(tmp_path / "b")
    store.add({**META, "id": "f" * 16}, {"config": {}})
    rev = store.rev
    items = [({**META, "id": f"{n:016x}", "at": META["at"] + n}, {"config": {"n": n}}, n == 1) for n in range(3)]
    written = store.write_many([*items, ({**META, "id": "f" * 16}, {"config": {}}, False)])
    assert len(store.entries) == 1 and len(written) == 4
    listed = store.list_many(written)
    assert len(listed) == 3 and store.rev == rev + 1 and all(e["imported"] for e in listed)
    assert [e["at"] - META["at"] for e in store.entries[:3]] == [2, 1, 0] and store.get(f"{1:016x}")["kept"]
    assert BackupStore(tmp_path / "b").entries == store.entries


def test_lost_key_is_reported_and_files_stay(tmp_path):
    store = BackupStore(tmp_path / "b")
    store.add(dict(META), {"config": {}})
    (tmp_path / "b" / "key").unlink()
    (tmp_path / "b" / "index.json").unlink()
    fresh = BackupStore(tmp_path / "b")
    assert fresh.entries == [] and "cannot be read" in fresh.warning
    assert (tmp_path / "b" / f"{META['id']}.sfmb").exists()


def test_listed_backups_the_key_cannot_open_are_not_listed(tmp_path):
    """A replaced key with the list intact: the warning names the file, it is not listed
    and stays; a key file of the wrong size is kept under another name, never overwritten."""
    folder = tmp_path / "b"
    store = BackupStore(folder)
    store.add(dict(META), {"config": {}}, kept=True)
    (folder / "key").write_bytes(bytes(32))
    replaced = BackupStore(folder)
    assert replaced.entries == [] and "1 backup file(s) cannot be read" in replaced.warning
    assert (folder / f"{META['id']}.sfmb").exists()
    replaced.add({**META, "id": "f" * 16}, {"config": {}})  # the index keeps the row of the hidden one
    original = store.key
    (folder / "key").write_bytes(original[:31])
    shortened = BackupStore(folder)
    damaged = list(folder.glob("key.damaged-*"))
    assert [p.read_bytes() for p in damaged] == [original[:31]] and len(shortened.key) == 32
    assert shortened.entries == [] and "cannot be read" in shortened.warning
    (folder / "key").write_bytes(original)  # the matching key is back: the file is listed again, still kept
    back = BackupStore(folder)
    assert [e["id"] for e in back.entries] == [META["id"]] and back.entries[0]["kept"]
    assert "1 backup file(s)" in back.warning  # now the one stored with the other key
    back.add({**META, "id": "f" * 16}, {"config": {}})  # imported again: a readable file replaces it
    assert len(json.loads((folder / "index.json").read_text())["backups"]) == 2 and BackupStore(folder).warning is None


def test_a_read_error_at_the_start_keeps_the_row_and_its_marks(tmp_path, monkeypatch):
    """A listed file that cannot be read at the start (disk error) is not listed but
    keeps its row: once it can be read again it is back with its mark "kept"."""
    folder = tmp_path / "b"
    store = BackupStore(folder)
    store.add(dict(META), {"config": {}}, kept=True)
    broken = folder / f"{META['id']}.sfmb"
    real_read = type(broken).read_bytes

    def failing_read(path):
        if path == broken:
            raise OSError(5, "Input/output error")
        return real_read(path)

    monkeypatch.setattr(type(broken), "read_bytes", failing_read)
    failed = BackupStore(folder)
    assert failed.entries == [] and "1 backup file(s)" in failed.warning
    assert [row["id"] for row in json.loads((folder / "index.json").read_text())["backups"]] == [META["id"]]
    monkeypatch.setattr(type(broken), "read_bytes", real_read)
    back = BackupStore(folder)
    assert [e["id"] for e in back.entries] == [META["id"]] and back.entries[0]["kept"] and back.warning is None


def test_a_list_that_cannot_be_read_keeps_its_marks(tmp_path, monkeypatch):
    """List of the backups: a read error of index.json at the start (disk error) leaves the
    file as it is for that run – the backups are listed from their files without the marks,
    a mark cannot be changed and the limit removes nothing – so "Kept" and "Imported" are
    back at the next start; a damaged list is kept as index.damaged-<time>."""
    folder = tmp_path / "b"
    store = BackupStore(folder)
    store.add(dict(META), {"config": {}}, kept=True)
    store.add({**META, "id": "e" * 16, "at": META["at"] + 1}, {"config": {}}, imported=True)
    index = folder / backup_store.INDEX
    saved = index.read_bytes()
    real_read = type(index).read_text

    def failing_read(path, *args, **kwargs):
        if path == index:
            raise OSError(5, "Input/output error")
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(type(index), "read_text", failing_read)
    unread = BackupStore(folder)
    assert sorted(e["id"] for e in unread.entries) == sorted([META["id"], "e" * 16])
    assert not any(e["kept"] or e["imported"] for e in unread.entries)
    assert unread.warning == backup_store.INDEX_UNREADABLE
    with pytest.raises(BackupError, match="list of the backups cannot be read"):
        unread.set_kept(META["id"], False)
    new = unread.add({**META, "id": "f" * 16, "at": META["at"] + 2}, {"config": {}})
    assert unread.prune(META["mac"], 1, spare={new["id"]}) == [] and len(unread.entries) == 3
    assert index.read_bytes() == saved
    monkeypatch.setattr(type(index), "read_text", real_read)
    back = BackupStore(folder)
    marks = {e["id"]: (e["kept"], e["imported"]) for e in back.entries}
    assert marks == {META["id"]: (True, False), "e" * 16: (False, True), "f" * 16: (False, False)}
    index.write_text("{broken")
    rebuilt = BackupStore(folder)
    assert len(rebuilt.entries) == 3 and rebuilt.warning is None
    assert [p.read_text() for p in folder.glob("index.damaged-*")] == ["{broken"]


async def test_the_files_are_checked_after_the_start(tmp_path):
    """The tags of the listed files are checked after the start, in steps (the servers do not
    wait for it); a file the key does not fit leaves the list then, keeps its row and is
    counted in the warning; the first read of the list finishes the check before it answers."""
    folder = tmp_path / "b"
    store = BackupStore(folder)
    for i in range(3):
        store.add({**META, "id": f"{i:016x}", "at": META["at"] + i}, {"config": {"n": i}})
    (folder / f"{1:016x}.sfmb").write_bytes((folder / f"{1:016x}.sfmb").read_bytes()[:-1] + b"x")   # changed file
    started = BackupStore(folder)
    assert len(started._pending) == 3 and [e["id"] for e in started._entries] == [f"{i:016x}" for i in (2, 1, 0)]
    rev = started.rev
    started.verify_pending(1)   # one step: the newest file is fine
    assert len(started._pending) == 2 and len(started._entries) == 3 and started._warning is None
    await started.verify_in_background()
    assert not started._pending and [e["id"] for e in started._entries] == [f"{i:016x}" for i in (2, 0)]
    assert "1 backup file(s) cannot be read" in started._warning and started.rev == rev + 1
    assert [row["id"] for row in json.loads((folder / "index.json").read_text())["backups"]][-1] == f"{1:016x}"
    # Without the background step: any read of the list finishes the check first
    again = BackupStore(folder)
    assert [e["id"] for e in again.entries] == [f"{i:016x}" for i in (2, 0)] and not again._pending
    assert "1 backup file(s)" in again.warning


def test_an_unreadable_key_turns_the_backups_off(tmp_path):
    """A key file that cannot be read (here: a folder) is never replaced: no backup is
    listed, stored or read until the next start, and the list stays as it is."""
    folder = tmp_path / "b"
    BackupStore(folder).add(dict(META), {"config": {}})
    index = (folder / "index.json").read_bytes()
    (folder / "key").rename(folder / "saved")
    (folder / "key").mkdir()
    off = BackupStore(folder)
    assert off.key is None and off.entries == [] and off.warning == backup_store.KEY_UNREADABLE
    with pytest.raises(BackupError, match="backups are off"):
        off.add({**META, "id": "f" * 16}, {"config": {}})
    with pytest.raises(BackupError):
        off.load(META["id"])
    assert (folder / "index.json").read_bytes() == index and (folder / "key").is_dir()
    (folder / "key").rmdir()
    (folder / "saved").rename(folder / "key")
    assert [e["id"] for e in BackupStore(folder).entries] == [META["id"]]


async def test_a_schedule_stores_again_when_the_newest_backup_cannot_be_read(backed, net):
    """With the key replaced the newest backup is not listed, so a run that stores only
    changes stores a new backup instead of comparing with one that cannot be restored."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    dev = mgr.devices[A]
    assert await mgr._backup(A, dev, "schedule", only_changed=True) is None  # unchanged
    (net.data / "backups" / "key").write_bytes(bytes(32))
    mgr.backups = BackupStore(net.data / "backups")
    assert mgr.backups_view()["warning"] and mgr.backups.get(first["id"]) is None
    entry = await mgr._backup(A, dev, "schedule", only_changed=True)
    assert entry is not None and mgr.backups.of("AABBCC00000A") == [entry]


def test_password_copy_opens_with_the_password_only(tmp_path):
    store = BackupStore(tmp_path / "b")
    store.add(dict(META), {"config": {"a": 1}}, kept=True)
    salt = bytes(16)
    key = backup_store.derive_key("ABCD-EFGH", salt)
    blob = store.sealed_copy(store.get(META["id"]), key, salt)
    header, _ = backup_store.read_header(blob)
    assert backup_store.password_salt(header) == salt
    meta, data = backup_store.open_sealed(key, blob, "wrong")
    assert data == {"config": {"a": 1}} and meta["kept"] is True and meta["id"] == META["id"]
    with pytest.raises(BackupError, match="wrong"):
        backup_store.open_sealed(store.key, blob, "wrong")


# ---------------------------------------------------------------- Fixed files of the format

# Files written by an earlier version of the app (format "SFMB1" of 3.11.0, format_version 1).
# They must stay readable: a change of the construction, the header or the key derivation
# fails here. FORMAT_KEY is the key of a stored file, FORMAT_PASSWORD the password of the
# downloaded file and of the store export that carries it (a combined export without
# "content", read by the backup import).
FORMAT_KEY = bytes(range(32))

FORMAT_PASSWORD = "ABCD-EFGH-JKMN-PQRS-TUVW"

FORMAT_META = {
    "id": "0123456789abcdef", "mac": "AABBCC00000A", "gen": 2, "at": 1_800_000_000, "reason": "manual",
    "parts": {"settings": True, "scripts": 0, "schedules": 0, "webhooks": 0}, "digest": "d" * 64,
    "device": "Kitchen", "model": "SNSW-001X16EU", "type": None, "fw": "1.4.0", "note": None,
}

FORMAT_DATA = {"config": {"sys": {"device": {"name": "Kitchen"}}}}

STORED_FILE = bytes.fromhex(
    "53464d42310a000000697b22666f726d6174223a227368656c6c792d6669726d776172652d6d616e616765722f6261636b757022"
    "2c22666f726d61745f76657273696f6e223a312c226e6f6e6365223a223364353933663430663939656466613862353237343938"
    "386633396337663463227d9eeaec4be6f7a4b97dd48fc878da4b65cd514ea1a586e5f46bb53e48fcaba50e1ce1a2e672f56a8dad"
    "475558cd375449813da4e7b89a83d56dd7525e79ba5da7c3a12d849d4ac3c2497bc0d8743c01836f22dfb7202755413a6695a248"
    "7335fe74e8bcfc46c67b6e9897a84a5dab95830be1825267bd63a95f2ae5e9edaeeab727a03262a166d5bb69d51b05b71d4cec8b"
    "0b6f4c7ddf7c20a42fb8b82ce8e46326819529688a9036cc063af76870faf74d18e5a6f39381d82abbd1abf19fe448952e73cd76"
    "3705afa6add46333bc7d66f41f1a7cfbd70d4e8f554d8654021e5245e57b79937f0f6c16ffd4041c4de4f41470fd3d162519f976"
    "f37e75ad41217d"
)

DOWNLOADED_FILE = bytes.fromhex(
    "53464d42310a000000c17b22666f726d6174223a227368656c6c792d6669726d776172652d6d616e616765722f6261636b757022"
    "2c22666f726d61745f76657273696f6e223a312c226e6f6e6365223a223364343130613732393633363864393534663564643730"
    "643939356165623739222c226b6466223a7b226e616d65223a22736372797074222c226e223a33323736382c2272223a382c2270"
    "223a312c2273616c74223a223030313132323333343435353636373738383939616162626363646465656666227d7d2f32387d58"
    "6993884b65b01ce1f914bca7fbe2b6451d526002529f5327fa3300248e9d6186fbb0b6c8eceacacbd6c54eaf08454f4229009545"
    "16d589379442d49b74f741c747bba4187bf3994d87955221b4d6292a0f0b80b06905655d6d2b9a413fa05525fcde82f1e81f1c5a"
    "40aae35f15f203d8fd11c1a9b6a9283fda02bc89222f62ac45c506920707536b3faab93df3ef1d3685e6577fd37bbf67fad2c8f6"
    "39d91c6ddbbccc064d8b00cc545d615c1a903afc1752cecdf9084c252684c9ecd3435e7be276c2431b440aea5d9ac886c67143f3"
    "028c565ab8ef7361fd2477cdd475807e72285f87f0d21745aacfe8f2aeb1c3e4672853ab1f1c1fc792a28ef991c64453c2bfe36e"
    "179bacde93"
)

EXPORT_FILE = bytes.fromhex(
    "504b03041400000000006481775d06f995fdff010000ff0100000d0000006d616e69666573742e6a736f6e7b0a2022666f726d61"
    "74223a20227368656c6c792d6669726d776172652d6d616e616765722f73746f72652d6578706f7274222c0a2022666f726d6174"
    "5f76657273696f6e223a20312c0a20226170705f76657273696f6e223a2022332e31312e30222c0a20226578706f72746564223a"
    "20313739353435303236392c0a20226b6466223a207b0a2020226e616d65223a2022736372797074222c0a2020226e223a203332"
    "3736382c0a20202272223a20382c0a20202270223a20312c0a20202273616c74223a202230303131323233333434353536363737"
    "38383939616162626363646465656666220a207d2c0a2022656e7472696573223a205b5d2c0a20226261636b757073223a205b0a"
    "20207b0a2020202270617468223a20224261636b7570732f4141424243433030303030412f303132333435363738396162636465"
    "662e73666d62222c0a20202022736861323536223a20223966353432653764626132613134636435613437396161363464356663"
    "3361616230373964643265626137636235363234623230316338343365653961653536222c0a2020202273697a65223a20343733"
    "0a20207d0a205d2c0a20227365616c223a2022353735303332366232326463663038383931663066323863386565313465616535"
    "35303735373961623538633061636537633336346331656165633733343164220a7d504b03041400000000006481775dc277f34c"
    "6d0000006d0000000e00000053484132353653554d532e7478743966353432653764626132613134636435613437396161363464"
    "356663336161623037396464326562613763623536323462323031633834336565396165353620204261636b7570732f41414242"
    "43433030303030412f303132333435363738396162636465662e73666d620a504b03041400000000006481775dc06a73c1d90100"
    "00d90100002a0000004261636b7570732f4141424243433030303030412f303132333435363738396162636465662e73666d6253"
    "464d42310a000000c17b22666f726d6174223a227368656c6c792d6669726d776172652d6d616e616765722f6261636b7570222c"
    "22666f726d61745f76657273696f6e223a312c226e6f6e6365223a22336434313061373239363336386439353466356464373064"
    "3939356165623739222c226b6466223a7b226e616d65223a22736372797074222c226e223a33323736382c2272223a382c227022"
    "3a312c2273616c74223a223030313132323333343435353636373738383939616162626363646465656666227d7d2f32387d5869"
    "93884b65b01ce1f914bca7fbe2b6451d526002529f5327fa3300248e9d6186fbb0b6c8eceacacbd6c54eaf08454f422900954516"
    "d589379442d49b74f741c747bba4187bf3994d87955221b4d6292a0f0b80b06905655d6d2b9a413fa05525fcde82f1e81f1c5a40"
    "aae35f15f203d8fd11c1a9b6a9283fda02bc89222f62ac45c506920707536b3faab93df3ef1d3685e6577fd37bbf67fad2c8f639"
    "d91c6ddbbccc064d8b00cc545d615c1a903afc1752cecdf9084c252684c9ecd3435e7be276c2431b440aea5d9ac886c67143f302"
    "8c565ab8ef7361fd2477cdd475807e72285f87f0d21745aacfe8f2aeb1c3e4672853ab1f1c1fc792a28ef991c64453c2bfe36e17"
    "9bacde93504b010214031400000000006481775d06f995fdff010000ff0100000d00000000000000000000008001000000006d61"
    "6e69666573742e6a736f6e504b010214031400000000006481775dc277f34c6d0000006d0000000e000000000000000000000080"
    "012a02000053484132353653554d532e747874504b010214031400000000006481775dc06a73c1d9010000d90100002a00000000"
    "000000000000008001c30200004261636b7570732f4141424243433030303030412f303132333435363738396162636465662e73"
    "666d62504b05060000000003000300cf000000e40400000000"
)


def test_files_of_earlier_versions_stay_readable(tmp_path):
    """A stored file opens with the key of the app, a downloaded file and a store export
    with their password – byte for byte as an earlier version wrote them (the store export
    through the backup import: it holds no firmware)."""
    assert backup_store.open_sealed(FORMAT_KEY, STORED_FILE, "wrong") == (FORMAT_META, FORMAT_DATA)
    header, _offset = backup_store.read_header(DOWNLOADED_FILE)
    salt = backup_store.password_salt(header)
    key = backup_store.derive_key(FORMAT_PASSWORD, salt)
    meta, data = backup_store.open_sealed(key, DOWNLOADED_FILE, "wrong")
    assert meta == {**FORMAT_META, "kept": True, "exported": 1_800_000_100} and data == FORMAT_DATA
    path = tmp_path / "export.zip"
    path.write_bytes(EXPORT_FILE)
    checked = store_transfer.read_export(path, FORMAT_PASSWORD, store_transfer.CONTENT_BACKUPS)
    assert checked["entries"] == [] and checked["key"] == key and checked["content"] is None
    assert [b["id"] for b in checked["backups"]] == [FORMAT_META["id"]] and checked["skipped"] == 0
    assert checked["backups"][0]["path"] == f"Backups/{FORMAT_META['mac']}/{FORMAT_META['id']}.sfmb"
    content = store_transfer.read_backup(path, checked["prefix"], checked["backups"][0])
    assert content == DOWNLOADED_FILE
    with pytest.raises(store_transfer.TransferError, match="Wrong export password"):
        store_transfer.read_export(path, "ABCD-EFGH-JKMN-PQRS-TUVX", store_transfer.CONTENT_BACKUPS)


# ---------------------------------------------------------------- Device side, Gen2+ (shelly_backup)


async def test_read_leaves_out_secrets_and_the_ha_script(one):
    """Passwords are removed, the Bluetooth proxy script of Home Assistant is no part,
    and code read in parts that cut a character is complete."""
    data = await shelly_backup.read(target_of(one))
    assert "pass" not in data["config"]["mqtt"] and "hunter2" not in json.dumps(data)
    assert [s["name"] for s in data["scripts"]] == ["auto-light.js"]
    assert data["scripts"][0]["code"] == SCRIPT and data["scripts"][0]["running"] is True
    assert len(data["schedules"]) == 1 and len(data["webhooks"]) == 1
    assert shelly_backup.summary(2, data) == {"settings": True, "scripts": 1, "schedules": 1, "webhooks": 1}


async def test_read_refuses_more_than_a_backup_holds(one, monkeypatch):
    """Backups, reading: a script larger than MAX_SCRIPT (also in its last part), more
    scripts, schedules or webhooks than allowed and too much code in all are refused."""
    size = len(SCRIPT.encode())
    one.chunk = 4096  # the whole script in one (last) part
    monkeypatch.setattr(shelly_backup, "MAX_SCRIPT", size - 1)
    with pytest.raises(ShellyError, match="A script on the device is larger"):
        await shelly_backup.read(target_of(one))
    monkeypatch.setattr(shelly_backup, "MAX_SCRIPT", size)
    one.chunk = 16
    monkeypatch.setattr(shelly_backup, "MAX_CODE", size - 1)
    with pytest.raises(ShellyError, match="The scripts on the device are larger"):
        await shelly_backup.read(target_of(one))
    monkeypatch.setattr(shelly_backup, "MAX_CODE", size)
    for name, key in (("MAX_SCRIPTS", "scripts"), ("MAX_SCHEDULES", "jobs"), ("MAX_WEBHOOKS", "hooks")):
        limit = getattr(shelly_backup, name)
        monkeypatch.setattr(shelly_backup, name, 0)
        with pytest.raises(ShellyError, match=f"The device lists more {key} than a backup holds"):
            await shelly_backup.read(target_of(one))
        monkeypatch.setattr(shelly_backup, name, limit)
    assert (await shelly_backup.read(target_of(one)))["scripts"][0]["code"] == SCRIPT


async def test_digest_ignores_what_changes_by_itself(one):
    before = await shelly_backup.read(target_of(one))
    one.config["sys"]["cfg_rev"] += 5
    one.config["sys"]["device"]["fw_id"] = "20260601-1/1.5.0"
    one.scripts[1]["running"] = False
    same = await shelly_backup.read(target_of(one))
    assert shelly_backup.digest(2, before) == shelly_backup.digest(2, same)
    one.config["switch:0"]["initial_state"] = "on"
    assert shelly_backup.digest(2, before) != shelly_backup.digest(2, await shelly_backup.read(target_of(one)))


async def test_compare_lists_differences_per_part(one):
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"].update(initial_state="restore_last", auto_off_delay=300.0)
    one.config["wifi"]["sta"].update(ssid="Guest", is_open=True)
    one.config["sys"]["device"]["profile"] = "cover"
    del one.config["input:0"]
    one.scripts[1]["code"] = SCRIPT + "// more\n"
    one.scripts[5] = {"name": "test.js", "enable": False, "running": False, "code": "x"}
    one.jobs[0]["timespec"] = "0 0 23 * * *"
    one.hooks.clear()
    diff = shelly_backup.compare(2, backup, await shelly_backup.read(target_of(one)))
    assert [(r["key"], r["device"], r["backup"]) for r in diff["settings"]["rows"]] == [
        ("switch:0 · initial_state", "restore_last", "off"),
        ("switch:0 · auto_off_delay", "300.0", "60.0"),
    ]
    assert diff["settings"]["skipped"] == [
        {"key": "sys · device.profile", "reason": "fixed"},
        {"key": "input:0 · type", "reason": "unknown"},
    ]
    assert shelly_backup.public_rows(diff["network"]["rows"]) == [
        {"key": "wifi · sta.ssid", "device": "Guest", "backup": "Home", "wifi_name": True}
    ]
    assert not any("wifi_name" in r for r in diff["settings"]["rows"])
    scripts = {r["key"]: r for r in shelly_backup.public_rows(diff["scripts"]["rows"])}
    assert scripts["auto-light.js"] == {
        "key": "auto-light.js",
        "state": "changed",
        "device_lines": 6,
        "backup_lines": 5,
        "autostart": True,
    }
    assert scripts["test.js"] == {"key": "test.js", "state": "extra", "device_lines": 1}
    assert [(r["state"], r["key"]) for r in diff["schedules"]["rows"]] == [("changed", "0 0 22 * * *")]
    assert [(r["state"], r["key"], r["backup"]) for r in diff["webhooks"]["rows"]] == [
        ("missing", "Motion", "input.toggle_on · 0")
    ]
    assert "item" not in shelly_backup.public_rows(diff["webhooks"]["rows"])[0]


async def test_restore_makes_the_chosen_parts_equal(one):
    """Settings, scripts, schedules and webhooks are written and read back; the network
    settings stay as they are unless named; a restart starts the scripts again."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"].update(initial_state="restore_last", auto_off_delay=300.0)
    one.config["wifi"]["sta"]["ssid"] = "Guest"
    one.scripts[1].update(code="broken", running=False)
    one.scripts[5] = {"name": "test.js", "enable": True, "running": True, "code": "x"}
    one.jobs.append({"id": 9, "enable": True, "timespec": "@sunset", "calls": []})
    one.hooks[0]["urls"] = ["http://192.168.1.9/x"]
    one.restart_for.add("switch:0")
    steps = []
    result = await shelly_backup.restore(
        target_of(one), backup, ["webhooks", "scripts", "settings", "schedules"], steps.append
    )
    assert steps == ["settings", "scripts", "schedules", "webhooks", "restart", "verify"]
    assert [(p["part"], p["total"], p["open"]) for p in result["parts"]] == [
        ("settings", 2, []),
        ("scripts", 2, []),
        ("schedules", 1, []),
        ("webhooks", 1, []),
    ]
    assert result["restart"] is True and result["confirmed"] and result["running"] == 1 and result["lost"] is None
    assert one.config["switch:0"]["initial_state"] == "off" and one.config["wifi"]["sta"]["ssid"] == "Guest"
    assert one.scripts[1]["code"] == SCRIPT and one.scripts[1]["running"] and 5 not in one.scripts
    assert shelly.BLE_PROXY_SCRIPT in [s["name"] for s in one.scripts.values()]  # never removed
    assert [j["id"] for j in one.jobs] == [1] and one.hooks[0]["urls"] == backup["webhooks"][0]["urls"]
    assert one.restarts == 1 and "WiFi.SetConfig" not in one.calls
    again = await shelly_backup.restore(target_of(one), backup, ["network"], steps.append)
    assert one.config["wifi"]["sta"]["ssid"] == "Home" and again["parts"][0]["total"] == 1
    assert "WiFi.SetConfig" in one.calls


async def test_refused_values_are_named_and_the_rest_is_written(one):
    """One refused value does not keep the others of its component from being
    restored; what the device does not report as in the backup stays open."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"].update(initial_state="on", auto_off=True, auto_off_delay=1.0)
    one.hooks.clear()
    one.refused |= {"auto_off", "input.toggle_on"}
    result = await shelly_backup.restore(target_of(one), backup, ["settings", "webhooks"], lambda _s: None)
    settings, webhooks = result["parts"]
    assert settings["total"] == 3 and [o["key"] for o in settings["open"]] == ["switch:0 · auto_off"]
    assert "invalid value" in settings["open"][0]["error"]
    assert one.config["switch:0"]["initial_state"] == "off" and one.config["switch:0"]["auto_off_delay"] == 60.0
    assert webhooks["open"][0]["key"] == "Motion" and "unknown event" in webhooks["open"][0]["error"]
    assert result["restart"] is None and result["confirmed"]


async def test_restore_skips_settings_a_newer_firmware_removed(one):
    """A backup made before an update that removed fields (ble.enable since Gen2+ 2.0.0):
    the preview and the restore skip them as unknown, write the rest and report no error."""
    one.config["ble"] = {"enable": True, "rpc": {"enable": True}, "observer": {"enable": False}}
    backup = await shelly_backup.read(target_of(one))
    one.config["ble"] = {"rpc": {"enable": False}}
    skipped = [
        {"key": "ble · enable", "reason": "unknown"},
        {"key": "ble · observer.enable", "reason": "unknown"},
    ]
    preview = shelly_backup.compare(2, backup, await shelly_backup.read(target_of(one)))
    assert preview["settings"]["skipped"] == skipped
    assert [row["key"] for row in preview["settings"]["rows"]] == ["ble · rpc.enable"]
    result = await shelly_backup.restore(target_of(one), backup, ["settings"], lambda _s: None)
    settings = result["parts"][0]
    assert (settings["total"], settings["open"], settings["skipped"]) == (1, [], skipped)
    assert one.config["ble"] == {"rpc": {"enable": True}} and result["confirmed"]


async def test_restore_reports_a_device_that_stops_answering(one):
    backup = await shelly_backup.read(target_of(one))
    one.config["wifi"]["sta"]["ssid"] = "Guest"
    real = one.rpc

    async def rpc(method, params=None):
        answer = await real(method, params)
        if method == "WiFi.SetConfig":
            one.down = True  # the device left for the other network
        return answer

    one.rpc = rpc
    result = await shelly_backup.restore(target_of(one), backup, ["network"], lambda _s: None)
    assert result["confirmed"] is False and result["lost"] == "TimeoutError"
    assert [o["key"] for o in result["parts"][0]["open"]] == ["wifi · sta.ssid"]
    one.down = False
    with pytest.raises(AuthError):
        one.rpc = lambda *_a: (_ for _ in ()).throw(AuthError("The Shelly rejected the password"))
        await shelly_backup.restore(target_of(one), backup, ["settings"], lambda _s: None)


@pytest.mark.parametrize("phase", ["read", "write", "verify"])
async def test_restore_has_an_overall_time_limit(one, monkeypatch, phase):
    """A device that answers every request, but ever so slowly: before anything is written the
    restore ends with an error; while it is written the rest is left out and the result read
    back; while the result is read nothing counts as confirmed."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"]["initial_state"] = "on"
    one.config["wifi"]["sta"]["ssid"] = "Guest"
    monkeypatch.setattr(shelly_backup, "RESTORE_S", 0.2)
    real, slow = one.rpc, {"read": "Shelly.GetConfig", "write": "WiFi.SetConfig", "verify": "Shelly.GetConfig"}[phase]
    seen = []

    async def rpc(method, params=None):
        seen.append(method)
        if method == slow and (phase != "verify" or "WiFi.SetConfig" in seen):
            await asyncio.sleep(5)
        return await real(method, params)

    one.rpc = rpc
    if phase == "read":
        with pytest.raises(ShellyError, match=f"^{shelly_backup.RESTORE_SLOW_READ}$"):
            await shelly_backup.restore(target_of(one), backup, ["settings", "network"], lambda _s: None)
        assert not any(method.endswith("SetConfig") for method in seen)
        return
    result = await shelly_backup.restore(target_of(one), backup, ["settings", "network"], lambda _s: None)
    settings, network = result["parts"]
    assert one.config["switch:0"]["initial_state"] == "off" and result["restart"] is None
    if phase == "write":
        assert result["lost"] == shelly_backup.RESTORE_SLOW_WRITE and result["confirmed"] is True
        assert settings["open"] == [] and [o["key"] for o in network["open"]] == ["wifi · sta.ssid"]
    else:
        assert result["lost"] == shelly_backup.RESTORE_SLOW_VERIFY and result["confirmed"] is False


@pytest.mark.parametrize("stop", ["deadline", "lost", "answer"])
async def test_stopped_restore_starts_only_completely_written_scripts(one, monkeypatch, stop):
    """A restore stopped while it writes a script (time limit, no answer to a part of the code or to
    the last request of the script): the scripts written before and the equal ones start, the
    interrupted one and those not reached stay stopped and are listed as open."""
    long_code = "let x = 'a';\n" * 400
    for number, name in enumerate(("done.js", "long.js", "next.js"), 5):
        one.scripts[number] = {"name": name, "enable": False, "running": True, "code": long_code + name}
    backup = await shelly_backup.read(target_of(one))
    for number in (5, 6, 7):
        one.scripts[number].update(code="old", running=number == 6)  # the interrupted one ran its old code
    one.scripts[1]["running"] = False  # equal to the backup, stopped
    monkeypatch.setattr(shelly_backup, "RESTORE_S", 0.3)
    real, started = one.rpc, []

    async def rpc(method, params=None):
        if method == "Script.Start":
            started.append(params["id"])
        interrupted = method == ("Script.SetConfig" if stop == "answer" else "Script.PutCode") and params["id"] == 6
        if interrupted and stop == "answer":
            await real(method, params)  # applied, only the answer is missing
        if interrupted and (stop == "answer" or params["append"]):
            if stop == "deadline":
                await asyncio.sleep(5)
            raise TimeoutError()
        return await real(method, params)

    one.rpc = rpc
    result = await shelly_backup.restore(target_of(one), backup, ["scripts"], lambda _s: None)
    assert result["lost"] == (shelly_backup.RESTORE_SLOW_WRITE if stop == "deadline" else "TimeoutError")
    assert result["confirmed"] is True and sorted(started) == [1, 5] and result["running"] == 2
    assert [one.scripts[i]["running"] for i in (1, 5, 6, 7)] == [True, True, False, False]
    assert one.scripts[5]["code"] == long_code + "done.js" and one.scripts[7]["code"] == "old"
    assert (one.scripts[6]["code"] == long_code + "long.js") is (stop == "answer")
    part = result["parts"][0]
    assert part["total"] == 3 and sorted(o["key"] for o in part["open"]) == ["long.js", "next.js"]


async def test_timeout_of_one_request_is_not_the_time_limit_of_the_restore(one):
    """A single request without an answer stays a lost connection (TimeoutError)."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"]["initial_state"] = "on"
    real = one.rpc

    async def rpc(method, params=None):
        if method == "Switch.SetConfig":
            raise TimeoutError()
        return await real(method, params)

    one.rpc = rpc
    result = await shelly_backup.restore(target_of(one), backup, ["settings"], lambda _s: None)
    assert result["lost"] == "TimeoutError" and result["confirmed"] is True


def test_key_derivations_are_limited(monkeypatch):
    """At most DERIVE_PARALLEL passwords are derived at the same time (32 MiB each); every
    one gets its turn, also after a failed one."""
    lock, running, most = threading.Lock(), [0], [0]

    def scrypt(_password, **_params):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        if _password == b"bad":
            raise ValueError("bad")
        return b"k" * backup_store.KEY_BYTES

    monkeypatch.setattr(backup_store.hashlib, "scrypt", scrypt)
    with ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(backup_store.derive_key, "bad" if n % 4 == 0 else "good", b"s" * 16) for n in range(12)]
    assert sum(job.exception() is None for job in jobs) == 9 and most[0] == backup_store.DERIVE_PARALLEL


def failing(device, method, error):
    """Let one RPC method of the fake raise error; every other method still answers."""
    real = device.rpc

    async def rpc(name, params=None):
        if name == method:
            raise error
        return await real(name, params)

    device.rpc = rpc


async def test_refused_script_is_named_and_the_rest_is_restored(one):
    """A script the device refuses to write is named under its key; the other scripts are
    still made equal to the backup and the restore goes on."""
    backup = await shelly_backup.read(target_of(one))
    one.scripts[1].update(code="broken")
    one.scripts[5] = {"name": "test.js", "enable": True, "running": True, "code": "x"}
    failing(one, "Script.PutCode", ShellyError("Device reports: out of memory"))
    result = await shelly_backup.restore(target_of(one), backup, ["scripts"], lambda _s: None)
    scripts = result["parts"][0]
    assert [o["key"] for o in scripts["open"]] == ["auto-light.js"]
    assert "out of memory" in scripts["open"][0]["error"]
    assert 5 not in one.scripts and result["lost"] is None


@pytest.mark.parametrize(
    ("part", "method"),
    [("settings", "Switch.SetConfig"), ("scripts", "Script.PutCode"), ("webhooks", "Webhook.Create")],
)
async def test_a_password_refused_while_writing_ends_the_restore(one, part, method):
    """A sign-in refusal of a write (after the read succeeded) is no refused value of one
    row: it ends the restore with the AuthError."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"]["initial_state"] = "on"
    one.scripts[1].update(code="broken")
    one.hooks.clear()
    failing(one, method, AuthError("The Shelly rejected the password"))
    with pytest.raises(AuthError):
        await shelly_backup.restore(target_of(one), backup, [part], lambda _s: None)


async def test_a_changed_certificate_ends_the_restore(one):
    """A certificate that needs a review is no refused row and no missing answer: a write
    or the wait after the restart that meets it ends the restore with that error."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"]["initial_state"] = "on"
    failing(one, "Switch.SetConfig", CertificateChangedError("changed", b"\x01" * 32))
    with pytest.raises(CertificateChangedError):
        await shelly_backup.restore(target_of(one), backup, ["settings"], lambda _s: None)


async def test_a_changed_certificate_after_the_restart_is_no_silence(shellys, one, monkeypatch):
    """A device that comes back from the restart with another certificate answers: the
    wait stops at once with the certificate error instead of running out as "no answer"."""
    calls = []

    async def get(_session, _origin, path, _auth=None, params=None):
        calls.append(path)
        raise CertificateChangedError("changed", b"\x01" * 32)

    async def restart(_session, _gen, _origin, _auth=None):
        return None

    monkeypatch.setattr(shelly, "device_get", get)
    monkeypatch.setattr(shelly, "restart", restart)
    with pytest.raises(CertificateChangedError):
        await shelly_backup._restart(target_of(one))
    assert calls == ["/shelly"]


async def test_a_write_without_an_answer_is_a_lost_device(one):
    """A timeout while writing one row is no refusal of that row: the writing stops, the
    device is named as lost and the row stays open without a device answer."""
    backup = await shelly_backup.read(target_of(one))
    one.config["switch:0"]["initial_state"] = "on"
    one.hooks.clear()
    failing(one, "Switch.SetConfig", TimeoutError())
    result = await shelly_backup.restore(target_of(one), backup, ["settings", "webhooks"], lambda _s: None)
    assert result["lost"] == "TimeoutError" and "Webhook.Create" not in one.calls
    assert result["parts"][0]["open"] == [{"key": "switch:0 · initial_state", "error": None}]


async def test_new_scripts_are_created_in_small_parts(one):
    backup = await shelly_backup.read(target_of(one))
    long_code = "// ☀\n" + "let x = 'ä';\n" * 400
    backup["scripts"].append({"id": 7, "name": "long.js", "enable": False, "running": True, "code": long_code})
    result = await shelly_backup.restore(target_of(one), backup, ["scripts"], lambda _s: None)
    created = next(s for s in one.scripts.values() if s["name"] == "long.js")
    assert created["code"] == long_code and created["running"] and not created["enable"]
    assert one.calls.count("Script.PutCode") > 4 and result["running"] == 2 and result["parts"][0]["open"] == []


# ---------------------------------------------------------------- Device side, Gen1


async def test_gen1_backup_and_restore(shellys):
    """Gen1: /settings without secrets and state, the actions, and the endpoints that
    write them back; what the device ignores is named."""
    device = shellys["http://192.168.1.10"] = FakeGen1()
    target = target_of(device, gen=1)
    backup = await shelly_backup.read(target)
    assert "password" not in backup["settings"]["login"] and "key" not in backup["settings"]["wifi_ap"]
    assert shelly_backup.summary(1, backup) == {"settings": True, "actions": 0}
    first = shelly_backup.digest(1, backup)
    device.settings.update(time="12:01", unixtime=1700000060)
    device.settings["relays"][0]["ison"] = True
    assert shelly_backup.digest(1, await shelly_backup.read(target)) == first
    device.settings.update(led_status_disable=True, mode="roller")
    device.settings["relays"][0].update(default_state="last", auto_off=300.0, schedule_rules=[])
    device.settings["mqtt"]["enable"] = True
    device.settings["coiot"]["update_period"] = 60
    device.settings["sntp"]["enabled"] = False
    device.settings["wifi_sta"]["ssid"] = "Guest"
    device.settings["wifi_ap"]["enabled"] = True
    device.actions["out_on_url"][0] = {"index": 0, "urls": ["http://192.168.1.2/on"], "enabled": True}
    diff = shelly_backup.compare(1, backup, await shelly_backup.read(target))
    assert {r["key"] for r in diff["settings"]["rows"]} == {
        "led_status_disable",
        "relays.0 · default_state",
        "relays.0 · auto_off",
        "relays.0 · schedule_rules",
        "mqtt · enable",
        "coiot · update_period",
        "sntp · enabled",
    }
    assert diff["settings"]["skipped"] == [{"key": "mode", "reason": "fixed"}]
    assert [(r["key"], r.get("wifi_name")) for r in diff["network"]["rows"]] == [("wifi_sta · ssid", True)]
    assert [(r["key"], r["device"], r["backup"]) for r in diff["actions"]["rows"]] == [
        ("out_on_url (0)", "http://192.168.1.2/on", "–")
    ]
    device.calls.clear()
    result = await shelly_backup.restore(target, backup, ["settings", "actions"], lambda _s: None)
    settings, actions = result["parts"]
    assert [o["key"] for o in settings["open"]] == ["sntp · enabled"] and actions["open"] == []
    assert device.settings["relays"][0]["schedule_rules"] == ["0700-0123456-on"]
    assert device.settings["wifi_sta"]["ssid"] == "Guest" and device.settings["wifi_ap"]["enabled"] is True
    writes = {path: dict(pairs) for path, pairs in device.calls if pairs}
    assert writes["/settings/relay/0"] == {
        "default_state": "off",
        "auto_off": "0.0",
        "schedule_rules": "0700-0123456-on",
    }
    assert writes["/settings"]["mqtt_enable"] == "false" and writes["/settings"]["coiot_update_period"] == "15"
    assert ("urls[]", "") in next(pairs for path, pairs in device.calls if path == "/settings/actions" and pairs)
    assert result["restart"] is None and result["running"] is None


async def test_gen1_without_readable_actions_is_partial(shellys):
    device = shellys["http://192.168.1.10"] = FakeGen1(actions=False)
    backup = await shelly_backup.read(target_of(device, gen=1))
    assert backup["actions"] is None
    assert shelly_backup.summary(1, backup) == {"settings": True, "actions": 0, "partial": True}
    assert shelly_backup.compare(1, backup, backup)["actions"] == {"rows": [], "skipped": []}


# ---------------------------------------------------------------- Manager: storing


async def test_backup_now_stores_logs_and_applies_the_retention(net, shellys):
    """A manual backup is stored encrypted and logged; more than backup_keep are
    removed oldest first (logged with the user "App"); a kept one does not count."""
    mgr = manager_with(net, shellys, backup_keep=2)
    await mgr.scan()
    first = await mgr.backup_now(A, "alice")
    assert first["reason"] == "manual" and first["fw"] == "1.4.0" and first["size"] > 100
    assert first["parts"] == {"settings": True, "scripts": 1, "schedules": 1, "webhooks": 1}
    stored = backup_events(mgr, "stored")[-1]
    assert stored["device"] == "Kitchen" and stored["user"] == "alice" and stored["size"] == first["size"]
    raw = b"".join(p.read_bytes() for p in (net.data / "backups").glob("*.sfmb"))
    assert b"auto-light" not in raw and b"Kitchen" not in raw
    mgr.keep_backup(first["id"], True)
    for _ in range(3):
        await mgr.backup_now(A, "alice")
    entries = mgr.backups.of("AABBCC00000A")
    assert len(entries) == 3 and sum(e["kept"] for e in entries) == 1
    pruned = backup_events(mgr, "pruned")
    assert len(pruned) == 1 and pruned[0]["user"] == "App" and pruned[0]["keep"] == 2
    state = next(d for d in mgr.public_state()["devices"] if d["id"] == A)
    assert state["backups"]["count"] == 3 and state["backups"]["kept"] == 1
    assert mgr.public_state()["backup_totals"]["devices"] == 1
    view = mgr.backups_view()
    kitchen = next(d for d in view["devices"] if d["id"] == A)
    assert len(kitchen["backups"]) == 3 and kitchen["none"] is None and "digest" not in kitchen["backups"][0]
    assert next(d for d in view["devices"] if d["id"] == B)["none"] == {"reason": None}


async def test_retention_never_removes_the_backup_just_stored(net, shellys, monkeypatch):
    """Retention with the clock behind the stored backups: the new backup is not the newest
    by its time, but it stays listed and readable (it still counts; nothing is removed now)."""
    mgr = manager_with(net, shellys, backup_keep=2)
    await mgr.scan()
    for _ in range(2):
        await mgr.backup_now(A, "alice")
    behind = time.time() - 86400
    monkeypatch.setattr(manager_backups.time, "time", lambda: behind)
    late = await mgr.backup_now(A, "alice")
    listed = [e["id"] for e in mgr.backups.of("AABBCC00000A")]
    assert late["id"] in listed and len(listed) == 3
    assert mgr.backups.load(late["id"])[0]["id"] == late["id"]
    assert backup_events(mgr, "pruned") == []


async def test_failed_backups_name_the_reason(backed, net, shellys):
    """Not reachable, asleep (battery device), a missing password and a sign-in block are
    told apart; a removed device is not backed up; nothing is stored."""
    mgr = backed
    fake(shellys, net, A).down = True
    with pytest.raises(ShellyError, match="Device not reachable"):
        await mgr.backup_now(A, "alice")
    assert mgr.devices[A]["backup_failed"]["reason"] == "unreachable"
    assert backup_events(mgr, "failed")[-1]["severity"] == "error"  # it should answer
    mgr.devices[A]["battery"] = True
    with pytest.raises(ShellyError):
        await mgr.backup_now(A, "alice")
    assert next(d for d in mgr.backups_view()["devices"] if d["id"] == A)["none"]["reason"] == "asleep"
    assert backup_events(mgr, "failed")[-1]["severity"] == "warning"  # it sleeps
    fake(shellys, net, A).down = False

    async def locked(_method, _params=None):
        raise AuthError("The Shelly requires a password – store it in the device's password dialog")

    fake(shellys, net, B).rpc = locked
    with pytest.raises(ShellyError, match="requires a password"):
        await mgr.backup_now(B, "alice")
    assert mgr.devices[B]["backup_failed"]["reason"] == "password"
    assert backup_events(mgr, "failed")[-1]["severity"] == "error"

    async def blocked(_method, _params=None):
        raise shelly.AuthBlockedError("The Shelly temporarily blocks sign-ins (too many attempts) – wait a few "
                                      "minutes and try again")

    # A sign-in block is no password problem: noted as failed ("Back up now" stays usable)
    fake(shellys, net, B).rpc = blocked
    with pytest.raises(ShellyError, match="temporarily blocks sign-ins"):
        await mgr.backup_now(B, "alice")
    assert mgr.devices[B]["backup_failed"]["reason"] == "failed"
    assert backup_events(mgr, "failed")[-1]["severity"] == "error"
    mgr.devices[C]["removed"] = 1
    with pytest.raises(ShellyError, match="Removed from Home Assistant"):
        await mgr.backup_now(C, "alice")
    assert mgr.backups.entries == []
    await mgr.backup_now(A, "alice")
    assert "backup_failed" not in mgr.devices[A]


async def test_back_up_now_for_several_devices(backed, net, shellys):
    mgr = backed
    fake(shellys, net, B).down = True
    with pytest.raises(ValueError):
        mgr.reserve_backup_run([A, A])
    with pytest.raises(ValueError):
        mgr.reserve_backup_run(["f" * 32])
    ids = mgr.reserve_backup_run("all")
    with pytest.raises(ShellyError, match="in progress"):
        mgr.reserve_backup_run([A])
    assert sorted(ids) == [A, B, C] and mgr.public_state()["backup_job"]["total"] == 3
    await mgr.run_backups(ids, "alice")
    job = mgr.public_state()["backup_job"]
    assert job["finished"] and job["done"] == 3
    results = {r["id"]: r for r in job["results"]}
    assert results[A]["result"] == "stored" and results[A]["size"] and results[B]["result"] == "unreachable"
    assert "Device not reachable" in results[B]["detail"] and len(mgr.backups.entries) == 2
    mgr.clear_backup_run()
    assert mgr.backup_job is None
    # One log entry for the run names every device; none per device
    assert not backup_events(mgr, "stored") and not backup_events(mgr, "failed")
    (entry,) = backup_events(mgr, "run")
    assert entry["severity"] == "error" and entry["user"] == "alice" and entry["devices"] == 3
    assert entry["stored"] == 2 and entry["result"] == "2 stored · 1 not backed up"
    findings = {f["device"]: f for f in entry["findings"]}
    assert [f["device"] for f in entry["findings"]] == sorted(findings, key=str.casefold)
    kitchen = findings[mgr.devices[A]["name"]]
    assert kitchen["result"] == "stored" and kitchen["severity"] == "success" and kitchen["size"] == results[A]["size"]
    assert kitchen["parts"] == results[A]["parts"] and "id" not in kitchen and "detail" not in kitchen
    down = findings[mgr.devices[B]["name"]]
    assert down["result"] == "unreachable" and down["severity"] == "error" and "Device not reachable" in down["detail"]


async def test_backup_run_rates_never_checked_devices_like_their_check(backed):
    """A device without a successful check is not backed up: an error if its check
    rated it an error (e.g. it did not answer), a warning otherwise (a battery device
    asleep)."""
    mgr = backed
    for device_id in (B, C):
        mgr.devices[device_id].pop("origin")
    mgr.devices[B].update(status=manager_core.STATUS_ERROR, error_level="error")
    mgr.devices[C].update(status=manager_core.STATUS_ASLEEP, error_level="warning", battery=True)
    await mgr.run_backups(mgr.reserve_backup_run([A, B, C]), "alice")
    (entry,) = backup_events(mgr, "run")
    findings = {f["device"]: f for f in entry["findings"]}
    assert findings[mgr.devices[B]["name"]]["severity"] == "error"
    assert findings[mgr.devices[C]["name"]]["severity"] == "warning"
    assert "not been checked" in findings[mgr.devices[C]["name"]]["detail"] and entry["severity"] == "error"


async def test_backup_run_refuses_a_restarting_device(backed, net, shellys):
    """A device restarting from the app is not read during the reboot: refused with the
    reason, not counted as unreachable."""
    mgr = backed
    mgr.restarting[B] = asyncio.Event()
    await mgr.run_backups(mgr.reserve_backup_run([A, B]), "alice")
    (entry,) = backup_events(mgr, "run")
    findings = {f["device"]: f for f in entry["findings"]}
    assert findings[mgr.devices[A]["name"]]["result"] == "stored"
    assert findings[mgr.devices[B]["name"]]["result"] == "refused"
    assert findings[mgr.devices[B]["name"]]["detail"] == "The Shelly is restarting"


async def test_backup_run_names_sleeping_devices_and_an_interruption(backed, net, shellys):
    """A battery device that does not answer is counted as asleep; a run the app stops
    is logged with what was done."""
    mgr = backed
    fake(shellys, net, B).down = True
    mgr.devices[B]["battery"] = True
    await mgr.run_backups(mgr.reserve_backup_run([A, B]), "alice")
    (entry,) = backup_events(mgr, "run")
    assert entry["result"] == "1 stored · 1 asleep" and entry["severity"] == "warning"
    assert {f["device"]: f["result"] for f in entry["findings"]} == {
        mgr.devices[A]["name"]: "stored",
        mgr.devices[B]["name"]: "asleep",
    }
    mgr.clear_backup_run()
    fake(shellys, net, B).down = False
    mgr.devices[B]["battery"] = False
    await mgr.run_backups(mgr.reserve_backup_run([A, B]), "alice")
    assert backup_events(mgr, "run")[-1]["severity"] == "success"
    mgr.clear_backup_run()

    async def stopped(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise asyncio.CancelledError

    mgr._backup_result = stopped
    with pytest.raises(asyncio.CancelledError):
        await mgr.run_backups(mgr.reserve_backup_run([A]), "alice")
    last = backup_events(mgr, "run")[-1]
    assert last["interrupted"] is True and last["severity"] == "warning" and mgr.backup_job["finished"]
    assert last["result"] == "0 stored · interrupted – the app stopped" and "findings" not in last


async def test_backup_run_stops_a_device_that_takes_too_long(backed, net, shellys, monkeypatch):
    """Backup runs: a device that does not finish within DEVICE_RUN_S ends "not stored"
    with the reason and is noted as failed; the other devices of the run are stored."""
    mgr = backed
    slow = fake(shellys, net, B)
    answer = slow.rpc

    async def hanging(method, params=None):
        if method == "Script.GetCode":
            await asyncio.sleep(30)
        return await answer(method, params)

    slow.rpc = hanging
    monkeypatch.setattr(manager_backups, "DEVICE_RUN_S", 0.2)
    await mgr.run_backups(mgr.reserve_backup_run([A, B]), "alice")
    results = {r["id"]: r for r in mgr.backup_job["results"]}
    assert results[A]["result"] == "stored" and results[B]["result"] == "refused"
    assert results[B]["detail"] == manager_backups.DEVICE_RUN_SLOW and results[B]["severity"] == "error"
    assert mgr.devices[B]["backup_failed"]["message"] == manager_backups.DEVICE_RUN_SLOW
    assert not mgr.backups.of("AABBCC00000B") and mgr.backup_job["finished"]


async def test_backups_of_one_device_stop_a_device_that_takes_too_long(backed, net, shellys, monkeypatch):
    """Backups of one device outside a run ("Back up now", the backup before an installation
    and the one "Before restore"): a device that is not read within DEVICE_RUN_S (it answers
    ever so slowly) fails like any backup with DEVICE_RUN_SLOW – nothing is stored, installed
    or restored, and the device is free again afterwards."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    slow = fake(shellys, net, A)
    slow.config["switch:0"]["initial_state"] = "on"
    answer = slow.rpc

    async def hanging(method, params=None):
        if method == "Script.GetCode":
            await asyncio.sleep(30)
        return await answer(method, params)

    slow.rpc = hanging
    monkeypatch.setattr(manager_backups, "DEVICE_RUN_S", 0.2)
    with pytest.raises(ShellyError, match=f"^{manager_backups.DEVICE_RUN_SLOW}$"):
        await mgr.backup_now(A, "alice")
    assert mgr.devices[A]["backup_failed"]["message"] == manager_backups.DEVICE_RUN_SLOW
    failed = backup_events(mgr, "failed")[-1]
    assert (failed["reason"], failed["severity"], failed["error"]) == ("manual", "error", manager_backups.DEVICE_RUN_SLOW)
    mgr.backup_before_install = True
    with pytest.raises(ShellyError, match="^Backup before the installation failed – nothing was installed: The device"):
        await mgr.backup_before_installation(A, mgr.devices[A], "alice")
    assert backup_events(mgr, "failed")[-1]["reason"] == "update"
    mgr.reserve_restore(backup["id"], ["settings"], False, "alice")
    await mgr.run_restore()
    assert mgr.restore_job["error"] == (
        f"The backup before the restore failed – nothing was restored: {manager_backups.DEVICE_RUN_SLOW}"
    )
    assert mgr.restore_job["finished"] and not mgr.restoring and slow.config["switch:0"]["initial_state"] == "on"
    assert [e["id"] for e in mgr.backups.of("AABBCC00000A")] == [backup["id"]]


# ---------------------------------------------------------------- Manager: installation and schedules


async def test_backup_before_the_installation(net, shellys, monkeypatch, quick_install):
    """With the option on, an installation stores a backup first; if that fails,
    nothing is installed and the reason is shown and logged."""
    mgr = manager_with(net, shellys, backup_before_install=True)
    triggered = []

    async def trigger(_session, _gen, origin, url, _auth=None):
        triggered.append(origin)
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    await mgr.scan()
    assert mgr.public_state()["backup_before_install"] is True
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    entry = mgr.backups.of("AABBCC00000A")[0]
    assert entry["reason"] == "update" and entry["note"] == "1.4.0 → 1.5.0" and entry["fw"] == "1.4.0"
    kinds = [(e["kind"], e.get("event")) for e in mgr.events.entries if e["kind"] in ("backup", "install")]
    assert kinds == [("backup", "stored"), ("install", "started"), ("install", "confirmed"), ("backup", "compared")]
    fake(shellys, net, C).down = True
    assert await mgr.install(C, mgr.devices[C]["sha256"], "alice") is False
    assert triggered == ["http://192.168.1.10"]
    assert "Backup before the installation failed – nothing was installed" in mgr.devices[C]["message"]
    failed = mgr.events.entries[-1]
    assert (failed["kind"], failed["event"], failed["severity"], failed["reason"]) == (
        "backup",
        "failed",
        "error",
        "update",
    )
    assert mgr.devices[C]["install_failed"] is True  # the file stays provided for a retry


async def test_schedule_backup_stores_only_changes(backed, net, shellys):
    """A backup run stores what changed since the newest backup; a sleeping battery
    device is counted as asleep (not failed, not left out, the run stays a success); a
    device that does not answer makes the run an error; one log entry per run."""
    mgr = backed
    data = {
        "name": "Weekly backup",
        "action": "backup",
        "time": "03:30",
        "repeat": {"kind": "daily"},
        "devices": "all",
        "pause": 0,
    }
    item = mgr.create_schedule(data, "alice")
    mgr.devices[C].update(battery=True)
    fake(shellys, net, C).down = True
    mgr.start_due(item["next"])
    await asyncio.gather(*list(mgr._timetable_tasks))
    run = mgr.events.entries[-1]
    assert run["kind"] == "schedule" and run["action"] == "Backup"
    assert run["result"] == "2 stored · 0 unchanged · 1 asleep · 0 not backed up" and run["severity"] == "success"
    assert "left_out" not in run and mgr.schedules[0]["last"]["counts"]["asleep"] == 1
    assert {f["device"]: (f["result"], f["severity"]) for f in run["findings"]}["Garage"] == ("asleep", "warning")
    assert not backup_events(mgr) and not mgr.notified
    entry = mgr.backups.of("AABBCC00000A")[0]
    assert entry["reason"] == "schedule" and entry["note"] == "Weekly backup"
    fake(shellys, net, A).config["switch:0"]["initial_state"] = "on"
    fake(shellys, net, B).down = True
    mgr.start_due(mgr.schedules[0]["next"])
    await asyncio.gather(*list(mgr._timetable_tasks))
    run = mgr.events.entries[-1]
    assert run["result"] == "1 stored · 0 unchanged · 1 asleep · 1 not backed up" and run["severity"] == "error"
    assert mgr.schedules[0]["last"]["severity"] == "error"  # a device that should answer did not
    assert len(mgr.backups.of("AABBCC00000A")) == 2 and "Hall" in mgr.notified[-1][1]
    fake(shellys, net, B).down = False
    mgr.start_due(mgr.schedules[0]["next"])
    await asyncio.gather(*list(mgr._timetable_tasks))
    assert mgr.events.entries[-1]["result"] == "0 stored · 2 unchanged · 1 asleep · 0 not backed up"
    assert mgr.schedules[0]["last"]["counts"]["unchanged"] == 2 and len(mgr.backups.entries) == 3


# ---------------------------------------------------------------- Manager: restoring


async def test_preview_and_restore(backed, net, shellys):
    """The preview lists the differences without changing anything; the restore stores
    a backup "Before restore" first, writes the chosen parts and logs the result."""
    mgr = backed
    device = fake(shellys, net, A)
    backup = await mgr.backup_now(A, "alice")
    device.config["switch:0"]["initial_state"] = "on"
    device.config["wifi"]["sta"]["ssid"] = "Guest"
    device.scripts[1]["code"] = "changed"
    calls = len(device.calls)
    preview = await mgr.preview_restore(backup["id"])
    assert preview["reachable"] and preview["other"] is None and preview["fw_differs"] is False
    assert preview["protection"] == "same" and preview["device"]["name"] == "Kitchen"
    counts = {p["part"]: len(p["rows"]) for p in preview["parts"]}
    assert counts == {"settings": 1, "scripts": 1, "schedules": 0, "webhooks": 0, "network": 1}
    assert preview["parts"][0]["rows"] == [{"key": "switch:0 · initial_state", "device": "on", "backup": "off"}]
    assert preview["parts"][-1]["rows"] == [
        {"key": "wifi · sta.ssid", "device": "Guest", "backup": "Home", "wifi_name": True}
    ]
    assert not any("SetConfig" in c or "Put" in c for c in device.calls[calls:])
    with pytest.raises(ValueError, match="not confirmed"):
        mgr.reserve_restore(backup["id"], ["network"], False, "alice")
    with pytest.raises(ValueError):
        mgr.reserve_restore(backup["id"], ["actions"], False, "alice")
    mgr.reserve_restore(backup["id"], ["scripts", "settings"], False, "alice")
    state = mgr.public_state()
    assert state["restore"]["steps"] == ["backup", "settings", "scripts", "verify"] and "user" not in state["restore"]
    assert state["busy"] == "Restoring a backup"
    for blocked in (
        lambda: mgr.reserve_check("all"),
        lambda: mgr.reserve_check("device", A),
        lambda: mgr._settings_device(A),
        lambda: mgr.reserve_restore(backup["id"], ["settings"], False, "a"),
        lambda: mgr.delete_backup(backup["id"], True),
    ):
        with pytest.raises(ShellyError):
            blocked()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is False
    await mgr.run_restore()
    job = mgr.public_state()["restore"]
    assert job["finished"] and job["error"] is None and job["safety"]
    assert [(p["part"], p["total"], p["open"]) for p in job["result"]["parts"]] == [
        ("settings", 1, []),
        ("scripts", 1, []),
    ]
    assert device.config["switch:0"]["initial_state"] == "off" and device.config["wifi"]["sta"]["ssid"] == "Guest"
    newest = mgr.backups.of("AABBCC00000A")[0]
    assert newest["reason"] == "restore" and len(mgr.backups.entries) == 2
    entry = backup_events(mgr, "restored")[-1]
    assert entry["severity"] == "success" and entry["changes"] == 2 and entry["not_applied"] == 0
    assert entry["restored"] == ["settings", "scripts"] and entry["user"] == "alice"
    assert not mgr.restoring and mgr.public_state()["busy"] is None
    mgr.clear_restore()
    assert mgr.public_state()["restore"] is None
    mgr.reserve_restore(backup["id"], ["network"], True, "alice")
    await mgr.run_restore()
    assert device.config["wifi"]["sta"]["ssid"] == "Home"


async def test_restore_only_to_the_device_of_the_backup(backed, net, shellys, monkeypatch):
    """Another device at the address, a device that does not answer and a failing
    backup "Before restore": nothing is written."""
    mgr = backed
    device = fake(shellys, net, A)
    backup = await mgr.backup_now(A, "alice")
    device.config["switch:0"]["initial_state"] = "on"
    real_info = shelly.device_info

    async def other_info(*args, **kwargs):
        return {**await real_info(*args, **kwargs), "mac": "AABBCC0000FF"}

    monkeypatch.setattr(shelly, "device_info", other_info)
    preview = await mgr.preview_restore(backup["id"])
    assert preview["other"] == {
        "backup_mac": "AABBCC00000A",
        "backup_model": "SNSW-001X16EU",
        "device_mac": "AABBCC0000FF",
        "device_model": "SNSW-001X16EU",
    }
    assert "parts" not in preview
    with pytest.raises(ShellyError, match=manager_backups.OTHER_SHELLY_NOT_STORED):
        await mgr.backup_now(A, "alice")
    assert [e["id"] for e in mgr.backups.entries] == [backup["id"]]
    mgr.reserve_restore(backup["id"], ["settings"], False, "alice")
    await mgr.run_restore()
    assert "Another device" in mgr.restore_job["error"] and device.config["switch:0"]["initial_state"] == "on"
    assert backup_events(mgr, "restore_failed")[-1]["severity"] == "error" and not mgr.restoring
    monkeypatch.setattr(shelly, "device_info", real_info)
    device.down = True
    net.asleep.add(A)
    preview = await mgr.preview_restore(backup["id"])
    assert preview["reachable"] is False and "Device not reachable" in preview["error"]
    net.asleep.clear()
    mgr.reserve_restore(backup["id"], ["settings"], False, "alice")
    await mgr.run_restore()
    assert "backup before the restore failed – nothing was restored" in mgr.restore_job["error"]
    device.down = False
    mgr.devices.pop(A)
    with pytest.raises(ShellyError, match="no longer listed"):
        await mgr.preview_restore(backup["id"])
    orphan = mgr.backups_view()["devices"][-1]
    assert orphan["id"] is None and orphan["name"] == "Kitchen" and len(orphan["backups"]) == 1


async def test_restore_checks_the_sealed_file_not_only_its_list_entry(backed, net, shellys):
    """Restore: the file of a backup must hold the backup its list entry names (sealed ID,
    device, model, kind); a file of another backup is refused before anything is written."""
    mgr = backed
    device = fake(shellys, net, A)
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(A, "alice")
    folder = net.data / "backups"
    one_file, other_file = folder / f"{first['id']}.sfmb", folder / f"{second['id']}.sfmb"
    content = other_file.read_bytes()
    one_file.write_bytes(content)
    calls = len(device.calls)
    mgr.reserve_restore(first["id"], ["settings"], False, "alice")
    await mgr.run_restore()
    assert mgr.restore_job["error"] == manager_backups.SEALED_MISMATCH
    assert not [c for c in device.calls[calls:] if c.endswith(("SetConfig", "PutCode", "Create", "Delete"))]
    assert len(mgr.backups.of("AABBCC00000A")) == 2 and backup_events(mgr, "restore_failed")


async def test_preview_of_a_backup_nested_too_deeply(backed, monkeypatch):
    """Restore preview: content nested too deeply to be compared is a refusal, not an error
    of the server."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")

    def deep(*_args):
        raise RecursionError

    monkeypatch.setattr(shelly_backup, "compare", deep)
    with pytest.raises(ShellyError, match="nested too deeply"):
        await mgr.preview_restore(backup["id"])


@pytest.mark.parametrize(
    ("gen", "data"),
    [
        (2, {"config": []}),
        (2, {"scripts": []}),
        (2, {"config": {}, "scripts": [{"id": 1, "code": "x"}]}),
        (2, {"config": {}, "scripts": [{"id": "1", "name": "s"}]}),
        (2, {"config": {}, "scripts": [{"id": 1, "name": "s", "code": 7}]}),
        (2, {"config": {}, "schedules": {"id": 1}}),
        (2, {"config": {}, "webhooks": [1]}),
        (2, {"config": {}, "schedules": [{}] * (shelly_backup.MAX_SCHEDULES + 1)}),
        (1, {"settings": [], "actions": None}),
        (1, {"settings": {}, "actions": []}),
    ],
)
async def test_a_backup_of_another_shape_is_neither_imported_nor_compared(backed, net, shellys, gen, data):
    """Backups from outside: content not shaped like a backup is refused by the import; one
    stored before (an earlier import) is refused by the preview before any request to the
    device, and by the restore before the backup "Before restore" – a clear refusal, never
    an error of the server."""
    with pytest.raises(BackupError, match="incomplete"):
        backup_store.clean_imported({**META, "gen": gen, "at": 1_700_000_000}, data)
    mgr = backed
    stored = mgr.backups.add({**META, "id": "d" * 16, "gen": gen, "at": int(time.time()) - 60}, data)
    count = len(mgr.backups.entries)
    net.asked.clear()
    calls = {origin: list(device.calls) for origin, device in shellys.items()}
    with pytest.raises(ShellyError, match="content is damaged"):
        await mgr.preview_restore(stored["id"])
    assert net.asked == [] and calls == {origin: device.calls for origin, device in shellys.items()}
    if gen == 2:  # the fake devices are Gen2+: the restore reaches the content
        mgr.reserve_restore(stored["id"], ["settings"], False, "alice")
        await mgr.run_restore()
        assert mgr.restore_job["error"] == manager_backups.NOT_WELL_FORMED and not mgr.restore_job["safety"]
        assert len(mgr.backups.entries) == count


def test_well_formed_backups_pass_the_shape_check():
    """Backups as the app reads them pass the check of imported backups (also Gen1 without actions)."""
    assert shelly_backup.well_formed(2, {"config": {}, "scripts": [{"id": 1, "name": "s", "code": "x"}]})
    assert shelly_backup.well_formed(2, {"config": {"sys": {}}, "schedules": None, "webhooks": [{"id": 1}]})
    assert shelly_backup.well_formed(1, {"settings": {"name": "x"}, "actions": None, "protected": True})
    assert backup_store.clean_imported({**META, "gen": 1, "at": 1_700_000_000}, {"settings": {}, "actions": {}})


async def test_restore_stopped_by_the_app_is_logged(backed, monkeypatch):
    """Restore: the app stops while a backup is restored – the restore ends with an error and
    a log entry, the device is released."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")

    async def endless(*_args, **_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(shelly_backup, "restore", endless)
    mgr.reserve_restore(backup["id"], ["settings"], False, "alice")
    task = asyncio.create_task(mgr.run_restore())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if mgr.restore_job["safety"]:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mgr.restore_job["error"] == manager_backups.RESTORE_STOPPED and mgr.restore_job["finished"]
    failed = backup_events(mgr, "restore_failed")[-1]
    assert failed["error"] == manager_backups.RESTORE_STOPPED and not mgr.restoring


async def test_restore_of_the_oldest_backup_keeps_it(net, shellys):
    """The retention after the backup "Before restore" leaves the backup being restored;
    it still counts and goes with the next backup of the device."""
    mgr = manager_with(net, shellys, backup_keep=2)
    await mgr.scan()
    fake(shellys, net, A)
    oldest = await mgr.backup_now(A, "alice")
    await mgr.backup_now(A, "alice")
    mgr.reserve_restore(oldest["id"], ["settings"], False, "alice")
    await mgr.run_restore()
    assert mgr.restore_job["error"] is None
    entries = mgr.backups.of("AABBCC00000A")
    assert len(entries) == 3 and entries[0]["reason"] == "restore" and entries[-1]["id"] == oldest["id"]
    assert backup_events(mgr, "pruned") == []
    await mgr.backup_now(A, "alice")
    assert oldest["id"] not in [e["id"] for e in mgr.backups.of("AABBCC00000A")]
    assert len(mgr.backups.of("AABBCC00000A")) == 2 and len(backup_events(mgr, "pruned")) == 2


# ---------------------------------------------------------------- Manager: download, import, export


async def test_download_and_import_roundtrip(backed, net, shellys):
    """A downloaded file opens only with its password; the import checks the device
    and whether the backup is stored already, and marks it as imported and kept."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    prepared = await mgr.prepare_backup_download(backup["id"], "alice")
    assert prepared["filename"].startswith("backup-plus1-") and prepared["filename"].endswith(".sfmb")
    with pytest.raises(ShellyError, match="expired"):
        mgr.use_backup_download("0" * 32)  # an outdated tab: refused, the download stays
    content, filename = mgr.use_backup_download(prepared["token"])
    assert filename == prepared["filename"] and b"auto-light" not in content
    assert mgr.use_backup_download(prepared["token"]) == (content, filename)  # another request: the same file
    assert len(backup_events(mgr, "downloaded")) == 1 and backup_events(mgr, "downloaded")[-1]["user"] == "alice"
    mgr.backup_download_sent(prepared["token"])  # sent completely once: DOWNLOAD_GRACE_S more
    assert mgr.use_backup_download(prepared["token"]) == (content, filename)  # its last request
    with pytest.raises(ShellyError, match="expired"):
        mgr.use_backup_download(prepared["token"])
    again = await mgr.prepare_backup_download(backup["id"], "alice")
    for _ in range(manager_core.DOWNLOAD_REQUESTS):
        mgr.use_backup_download(again["token"])
    with pytest.raises(ShellyError, match="expired"):  # its requests used up
        mgr.use_backup_download(again["token"])
    with pytest.raises(BackupError, match="no backup of this app"):
        await mgr.stage_backup_import(A, chunks(b"SFMB" + bytes(200)), 204)
    with pytest.raises(ValueError, match="too large"):
        await mgr.stage_backup_import(A, chunks(bytes(10)), backup_store.MAX_FILE + 1)
    stored_file = next((net.data / "backups").glob("*.sfmb")).read_bytes()
    with pytest.raises(BackupError, match="not downloaded with a password"):
        await mgr.stage_backup_import(A, chunks(stored_file), len(stored_file))
    staged = await mgr.stage_backup_import(A, chunks(content), len(content))
    with pytest.raises(ShellyError, match="no longer available"):
        await mgr.check_backup_import("0" * 32, prepared["password"])  # refused, the file stays
    with pytest.raises(BackupError, match="Wrong password"):
        await mgr.check_backup_import(staged["token"], "AAAA-BBBB-CCCC-DDDD-EEEE")
    checked = await mgr.check_backup_import(staged["token"], prepared["password"].lower())
    assert checked["known"] is True and checked["other"] is None
    with pytest.raises(ShellyError, match="cannot be imported"):
        mgr.confirm_backup_import(staged["token"], "alice")
    staged = await mgr.stage_backup_import(B, chunks(content), len(content))
    checked = await mgr.check_backup_import(staged["token"], prepared["password"])
    assert checked["other"]["backup_mac"] == "AABBCC00000A" and checked["other"]["device_mac"] == "AABBCC00000B"
    mgr.delete_backup(backup["id"], True, "alice")
    assert backup_events(mgr, "deleted") and mgr.backups.entries == []
    staged = await mgr.stage_backup_import(A, chunks(content), len(content))
    checked = await mgr.check_backup_import(staged["token"], prepared["password"])
    assert checked == {
        "backup": {**backup, "size": len(content), "kept": True, "imported": True},
        "other": None,
        "known": False,
    }
    entry = mgr.confirm_backup_import(staged["token"], "bob")
    assert entry["imported"] and entry["kept"] and entry["at"] == backup["at"] and entry["id"] == backup["id"]
    assert backup_events(mgr, "imported")[-1]["user"] == "bob"
    with pytest.raises(ShellyError):
        mgr.confirm_backup_import(staged["token"], "bob")
    device = fake(shellys, net, A)
    device.config["switch:0"]["initial_state"] = "on"
    mgr.reserve_restore(entry["id"], ["settings"], False, "bob")
    await mgr.run_restore()
    assert device.config["switch:0"]["initial_state"] == "off"


async def test_imports_are_refused_while_the_list_cannot_be_read(backed, net, shellys, monkeypatch):
    """List of the backups: while index.json could not be read at the start, an imported
    backup would lose its marks "Kept" and "Imported" at the next start (the list is built
    from the files then) – the import of a file and of a backup export are refused with the
    reason before anything is stored (a checked file stays staged); a new backup without a
    mark is stored as usual."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    prepared = await mgr.prepare_backup_download(backup["id"], "alice")
    content, _filename = mgr.use_backup_download(prepared["token"])
    data, _password, _answer = await backup_export_bytes(mgr)
    mgr.delete_backup(backup["id"], True, "alice")
    staged = await mgr.stage_backup_import(A, chunks(content), len(content))
    await mgr.check_backup_import(staged["token"], prepared["password"])
    monkeypatch.setattr(mgr.backups, "_index_unread", True)
    with pytest.raises(BackupError, match="^The list of the backups cannot be read.*cannot be imported"):
        mgr.confirm_backup_import(staged["token"], "bob")
    with pytest.raises(BackupError, match="^The list of the backups cannot be read"):
        await mgr.stage_backup_import(A, chunks(content), len(content))
    with pytest.raises(BackupError, match="^The list of the backups cannot be read"):
        await mgr.stage_backup_store_import_part(chunks(data), len(data), len(data), 0, None)
    with pytest.raises(BackupError, match="^The list of the backups cannot be read"):
        mgr.backups.write_many([({**backup}, {"config": {}}, True)])
    assert mgr.backups.entries == [] and not list((net.data / "backups").glob("*.sfmb"))
    again = await mgr.backup_now(A, "alice")
    assert not again["kept"] and not again["imported"]
    monkeypatch.setattr(mgr.backups, "_index_unread", False)
    assert mgr.confirm_backup_import(staged["token"], "bob")["imported"]


async def backup_export_bytes(mgr, user="alice"):
    """Export every backup; returns (ZIP bytes, password, answer of the preparation)."""
    prepared = await mgr.prepare_backup_store_export(user)
    path, filename = await mgr.build_backup_store_export(prepared["token"], "3.15.0")
    assert filename == prepared["filename"] and filename.startswith("shelly-backups-")
    data = path.read_bytes()
    path.unlink()
    return data, prepared["password"], prepared


async def stage_backups(mgr, data):
    """Stage a backup export in one part (the route receives it in parts)."""
    answer = await mgr.stage_backup_store_import_part(chunks(data), len(data), len(data), 0, None)
    return answer["token"]


def manifest_of(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return json.loads(archive.read("manifest.json")), set(archive.namelist())


def device_folder(mgr, path):
    """The path of a backup in the layout of earlier versions: one folder per device
    (Backups/<MAC>/<id>.sfmb instead of Backups/<id>.sfmb)."""
    backup_id = path.removeprefix("Backups/").removesuffix(".sfmb")
    return f"Backups/{mgr.backups.get(backup_id)['mac']}/{backup_id}.sfmb"


def in_device_folders(mgr, data, password):
    """A backup export as earlier versions wrote it: the backups in one folder per device
    (manifest, SHA256SUMS.txt and archive names), sealed with the export password."""
    manifest, names = manifest_of(data)
    body = {k: v for k, v in manifest.items() if k != "seal"}
    body["backups"] = [{**b, "path": device_folder(mgr, b["path"])} for b in body["backups"]]
    key = backup_store.derive_key(store_transfer.normalize_password(password), bytes.fromhex(body["kdf"]["salt"]))
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        dst.writestr("manifest.json", json.dumps({**body, "seal": store_transfer._seal(key, body)}))
        dst.writestr("SHA256SUMS.txt", "".join(f"{b['sha256']}  {b['path']}\n" for b in body["backups"]))
        for name in sorted(names - {"manifest.json", "SHA256SUMS.txt"}):
            dst.writestr(device_folder(mgr, name), src.read(name))
    return out.getvalue()


def combined_export(mgr, folder, password=FORMAT_PASSWORD):
    """A store export as 3.11.0 up to 3.15.0-rc2 wrote it: the firmware and the backups in
    one file, the backups in one folder per device, the manifest without "content" (sealed
    like those)."""
    salt = secrets.token_bytes(backup_store.SALT_BYTES)
    key = backup_store.derive_key(password, salt)
    firmware, backups = folder / "fw.zip", folder / "bk.zip"
    store_transfer.build_export(data_paths.FW_DIR, dict(mgr.firmware), key, salt, "3.14.2", firmware)
    files, _ = mgr._export_backups([dict(e) for e in mgr.backups.entries], key, salt)
    store_transfer.build_backup_export(files, key, salt, "3.14.2", backups)
    out = io.BytesIO()
    with zipfile.ZipFile(firmware) as fw, zipfile.ZipFile(backups) as bk, zipfile.ZipFile(out, "w") as dst:
        body = {k: v for k, v in json.loads(fw.read("manifest.json")).items() if k not in ("seal", "content")}
        backups = json.loads(bk.read("manifest.json"))["backups"]
        body["backups"] = [{**b, "path": device_folder(mgr, b["path"])} for b in backups]
        dst.writestr("manifest.json", json.dumps({**body, "seal": store_transfer._seal(key, body)}))
        for src in (fw, bk):
            for name in src.namelist():
                if name not in ("manifest.json", "SHA256SUMS.txt"):
                    dst.writestr(device_folder(mgr, name) if src is bk else name, src.read(name))
    return out.getvalue()


async def test_backup_export_carries_every_backup_and_nothing_else(backed, net, shellys, tmp_path):
    """The backup export holds every backup (encrypted with the key of the export password,
    marked "backups", no firmware), named by its ID only: no MAC address in the paths, the
    manifest or anywhere else in clear text; its import stores the ones that are missing,
    the "Kept" mark comes along, the "Imported" mark is set. The store export holds no
    backup."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(B, "alice")
    mgr.keep_backup(first["id"], True)
    helpers.store(mgr, "Plus1", "1.3.0")
    data, password, prepared = await backup_export_bytes(mgr)
    assert prepared["backups"] == 2 and prepared["native_backups"] == 0 and prepared["size"] > 0
    assert prepared["expires_in"] == manager_transfer.EXPORT_TTL_S and len(prepared["password"]) == 24
    manifest, names = manifest_of(data)
    assert manifest["content"] == "backups" and manifest["entries"] == [] and len(manifest["backups"]) == 2
    files = {f"Backups/{first['id']}.sfmb", f"Backups/{second['id']}.sfmb"}
    assert names == {"manifest.json", "SHA256SUMS.txt", *files} and {b["path"] for b in manifest["backups"]} == files
    assert b"auto-light" not in data and password.encode() not in data
    for mac in {mgr.backups.get(first["id"])["mac"], mgr.backups.get(second["id"])["mac"]}:
        assert len(mac) == 12 and mac.encode() not in data and mac.lower().encode() not in data
    event = backup_events(mgr, "store_exported")[-1]
    assert event["backups"] == 2 and event["native_backups"] == 0 and event["damaged"] == 0 and event["user"] == "alice"

    store_prepared = await mgr.prepare_export("alice")
    assert "backups" not in store_prepared and "native_backups" not in store_prepared
    path, _name = await mgr.build_export(store_prepared["token"], "3.15.0")
    firmware, names = manifest_of(path.read_bytes())
    path.unlink()
    assert firmware["content"] == "firmware" and "backups" not in firmware
    assert not any(n.startswith("Backups/") for n in names)

    mgr.delete_backup(first["id"], True, "alice")
    token = await stage_backups(mgr, data)
    summary = await mgr.check_backup_store_import(token, password.lower())
    assert summary == {"exported": manifest["exported"], "backups": 2, "backups_new": 1, "files_skipped": 0}
    with pytest.raises(ValueError, match="Confirmation incomplete"):
        await mgr.confirm_backup_store_import(token, "bob", False)
    counts = await mgr.confirm_backup_store_import(token, "bob", True)
    assert counts == {"backups": 1, "same": 1, "damaged": 0, "files_skipped": 0}
    assert backup_events(mgr, "store_imported")[-1]["backups"] == 1
    restored = mgr.backups.get(first["id"])
    assert restored["kept"] and restored["imported"] and restored["at"] == first["at"]
    assert not mgr.backups.get(second["id"])["imported"]
    assert mgr.backups.load(first["id"])[1]["scripts"][0]["code"] == SCRIPT
    assert not any(p.name.startswith(manager_transfer.BACKUP_IMPORT_PREFIX) for p in data_paths.FW_DIR.iterdir())
    with pytest.raises(ShellyError, match="No pending import"):
        await mgr.confirm_backup_store_import(token, "bob", True)
    target = tmp_path / "x.zip"
    renamed = f"Backups/{first['id'][:-1]}{'0' if first['id'][-1] != '0' else '1'}.sfmb"
    target.write_bytes(data.replace(f"Backups/{first['id']}.sfmb".encode(), renamed.encode()))
    with pytest.raises(store_transfer.TransferError):
        store_transfer.read_export(target, store_transfer.normalize_password(password), "backups")


async def test_backup_export_of_earlier_versions_with_device_folders_is_imported(backed, net, shellys):
    """A backup export as earlier versions wrote it, with one folder per device
    (Backups/<MAC>/<id>.sfmb), is checked and imported like one with the backups named by
    their ID; the MAC address of a backup comes from its encrypted file either way."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(B, "alice")
    macs = {b["id"]: mgr.backups.get(b["id"])["mac"] for b in (first, second)}
    data, password, _prepared = await backup_export_bytes(mgr)
    old = in_device_folders(mgr, data, password)
    _manifest, names = manifest_of(old)
    assert {f"Backups/{mac}/{backup_id}.sfmb" for backup_id, mac in macs.items()} < names
    mgr.delete_backup(first["id"], True, "alice")
    mgr.delete_backup(second["id"], True, "alice")
    token = await stage_backups(mgr, old)
    summary = await mgr.check_backup_store_import(token, password)
    assert summary["backups"] == 2 and summary["backups_new"] == 2 and summary["files_skipped"] == 0
    counts = await mgr.confirm_backup_store_import(token, "bob", True)
    assert counts == {"backups": 2, "same": 0, "damaged": 0, "files_skipped": 0}
    assert {backup_id: mgr.backups.get(backup_id)["mac"] for backup_id in macs} == macs


async def test_combined_export_of_earlier_versions_goes_through_both_imports(backed, net, shellys, tmp_path):
    """A store export of 3.11.0 up to 3.15.0-rc2 (firmware and backups in one file): the
    store import takes the firmware and names the backups it leaves out, the backup import
    takes the backups and names the firmware it leaves out – neither stores the other part."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    name, _sha = helpers.store(mgr, "Plus1", "1.3.0")
    data = combined_export(mgr, tmp_path)
    assert "content" not in manifest_of(data)[0]
    mgr.delete_backup(backup["id"], True, "alice")
    files = len(mgr.firmware)  # with the files the check downloaded
    for stored in list(mgr.firmware):
        (data_paths.FW_DIR / stored).unlink()
    mgr.firmware.clear()

    token = await stage_backups(mgr, data)
    summary = await mgr.check_backup_store_import(token, FORMAT_PASSWORD)
    assert summary["backups"] == 1 and summary["backups_new"] == 1 and summary["files_skipped"] == files
    counts = await mgr.confirm_backup_store_import(token, "bob")
    assert counts["backups"] == 1 and counts["files_skipped"] == files
    assert mgr.backups.get(backup["id"])["imported"] and not mgr.firmware

    mgr.delete_backup(backup["id"], True, "bob")
    token = (await stage_import(mgr, chunks(data), len(data)))["token"]
    summary = await mgr.check_import(token, FORMAT_PASSWORD)
    assert len(summary["new"]) == files and summary["backups_skipped"] == 1
    counts = await mgr.confirm_import(token, "bob")
    assert counts["stored"] == files and counts["backups_skipped"] == 1
    assert name in mgr.firmware and mgr.backups.get(backup["id"]) is None


async def test_backup_import_leaves_the_firmware_of_a_combined_file_unread(backed, net, shellys, tmp_path, monkeypatch):
    """The firmware of a combined file is neither hashed nor read by the backup import: a
    changed firmware file does not matter, a changed backup does."""
    mgr = backed
    await mgr.backup_now(A, "alice")
    helpers.store(mgr, "Plus1", "1.3.0")
    path = tmp_path / "old.zip"
    path.write_bytes(combined_export(mgr, tmp_path))
    read = []
    real = store_transfer._check_member

    def check_member(archive, name, entry):
        read.append(name)
        real(archive, name, entry)

    monkeypatch.setattr(store_transfer, "_check_member", check_member)
    checked = store_transfer.read_export(path, FORMAT_PASSWORD, store_transfer.CONTENT_BACKUPS)
    assert checked["entries"] == [] and checked["skipped"] == len(mgr.firmware) and len(checked["backups"]) == 1
    assert read and all(n.startswith("Backups/") for n in read)


async def test_each_import_refuses_the_other_kind_of_file(backed, net, shellys, tmp_path):
    """A backup export in the store import, a firmware export in the backup import, and a
    file whose own part is empty: refused with a clear message, nothing stored. A content
    this version does not know is refused too."""
    mgr = backed
    await mgr.backup_now(A, "alice")
    helpers.store(mgr, "Plus1", "1.3.0")
    backups, backup_password, _ = await backup_export_bytes(mgr)
    prepared = await mgr.prepare_export("alice")
    path, _name = await mgr.build_export(prepared["token"], "3.15.0")
    firmware = path.read_bytes()
    path.unlink()
    count, events = len(mgr.backups.entries), len(mgr.events.entries)

    token = (await stage_import(mgr, chunks(backups), len(backups)))["token"]
    with pytest.raises(store_transfer.TransferError, match="backups only – import it with “Import backups”"):
        await mgr.check_import(token, backup_password)
    with pytest.raises(ShellyError, match="not been checked"):
        await mgr.confirm_import(token)
    token = await stage_backups(mgr, firmware)
    with pytest.raises(store_transfer.TransferError, match="firmware store only – import it with “Import firmware”"):
        await mgr.check_backup_store_import(token, prepared["password"])
    with pytest.raises(ShellyError, match="not been checked"):
        await mgr.confirm_backup_store_import(token, "bob")
    assert len(mgr.backups.entries) == count and len(mgr.events.entries) == events

    old = tmp_path / "old.zip"  # 3.11.0: an empty firmware store with one backup
    old.write_bytes(EXPORT_FILE)
    with pytest.raises(store_transfer.TransferError, match="backups only – import it with “Import backups”"):
        store_transfer.read_export(old, FORMAT_PASSWORD, store_transfer.CONTENT_FIRMWARE)
    mgr.backups.entries.clear()
    no_backups = combined_export(mgr, tmp_path)
    old.write_bytes(no_backups)
    with pytest.raises(store_transfer.TransferError, match="firmware store only – import it with “Import firmware”"):
        store_transfer.read_export(old, FORMAT_PASSWORD, store_transfer.CONTENT_BACKUPS)
    firmware = dict(mgr.firmware)
    mgr.firmware.clear()
    old.write_bytes(combined_export(mgr, tmp_path))  # neither part: nothing to point to
    with pytest.raises(store_transfer.TransferError, match="holds no backups – nothing to import"):
        store_transfer.read_export(old, FORMAT_PASSWORD, store_transfer.CONTENT_BACKUPS)
    with pytest.raises(store_transfer.TransferError, match="holds no firmware – nothing to import"):
        store_transfer.read_export(old, FORMAT_PASSWORD, store_transfer.CONTENT_FIRMWARE)
    mgr.firmware.update(firmware)

    def resealed(data, password, **changes):
        manifest, _names = manifest_of(data)
        body = {k: v for k, v in {**manifest, **changes}.items() if k != "seal"}
        key = backup_store.derive_key(store_transfer.normalize_password(password), bytes.fromhex(body["kdf"]["salt"]))
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
            for name in src.namelist():
                content = src.read(name)
                if name == "manifest.json":
                    content = json.dumps({**body, "seal": store_transfer._seal(key, body)}).encode()
                dst.writestr(name, content)
        return out.getvalue()

    old.write_bytes(resealed(backups, backup_password, content="settings"))
    for part in store_transfer.CONTENTS[1:]:
        with pytest.raises(store_transfer.TransferError, match="not supported"):
            store_transfer.read_export(old, store_transfer.normalize_password(backup_password), part)


async def test_backup_import_follows_the_rules_of_the_store_import(backed, net, shellys, monkeypatch):
    """Refused during a check, one import at a time (shared with the store import), no
    check starts while it stores, the slots of both imports are separate; a confirmed
    backup import answers the first-start question unless the welcome dialog keeps it."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    data, password, _ = await backup_export_bytes(mgr)
    mgr.delete_backup(first["id"], True, "alice")
    helpers.store(mgr, "Plus1", "1.3.0")
    store_prepared = await mgr.prepare_export("alice")
    path, _name = await mgr.build_export(store_prepared["token"], "3.15.0")
    firmware = path.read_bytes()
    path.unlink()
    store_token = (await stage_import(mgr, chunks(firmware), len(firmware)))["token"]

    token = await stage_backups(mgr, data)
    assert mgr._import.get(store_token) is not None  # a backup import never drops a staged store import
    await mgr.check_backup_store_import(token, password)
    assert (await mgr.check_import(store_token, store_prepared["password"]))["files"] == len(mgr.firmware)
    monkeypatch.setattr(type(mgr), "checking", property(lambda self: getattr(self, "busy_for_test", False)))
    mgr.busy_for_test = True
    with pytest.raises(ShellyError, match="during a check"):
        await mgr.confirm_backup_store_import(token, "bob")
    mgr.busy_for_test = False
    async with mgr._import_lock:
        with pytest.raises(ShellyError, match="Another import"):
            await mgr.confirm_backup_store_import(token, "bob")
        with pytest.raises(ShellyError, match="Another import"):
            await mgr.stage_backup_store_import_part(chunks(data), len(data), len(data), 0, None)
        with pytest.raises(ShellyError, match="Another import"):
            await mgr.check_backup_store_import(token, password)

    storing = []
    real = type(mgr)._import_backups

    async def watched(self, staged):
        storing.append(self._import_storing)  # blocks checks and schedule runs (reserve_check, run_blocker)
        return await real(self, staged)

    monkeypatch.setattr(type(mgr), "_import_backups", watched)
    mgr.first_start_open = True
    mgr.schedule_changed.clear()
    counts = await mgr.confirm_backup_store_import(token, "bob", True, keep_first_start=True)
    assert counts["backups"] == 1 and storing == [True] and mgr._import_storing is False
    assert mgr.first_start_open and not mgr.schedule_changed.is_set()
    await mgr.confirm_import(store_token, "bob")
    assert not mgr.first_start_open and mgr.schedule_changed.is_set()  # the second import answers it
    assert not [e for e in mgr.events.list() if e["kind"] == "setup"]

    mgr.delete_backup(first["id"], True, "alice")
    mgr.first_start_open = True
    token = await stage_backups(mgr, data)
    await mgr.check_backup_store_import(token, password)
    mgr.cancel_backup_store_import("0" * 32)  # a wrong token drops nothing
    await mgr.confirm_backup_store_import(token, "bob")
    assert not mgr.first_start_open
    token = await stage_backups(mgr, data)
    mgr.cancel_backup_store_import(token)
    with pytest.raises(ShellyError, match="No pending import"):
        await mgr.check_backup_store_import(token, password)


async def test_backup_export_and_import_limits(backed, net, shellys, monkeypatch):
    """No backups: nothing to export; free disk space; a token that serves requests until
    DOWNLOAD_GRACE_S after one was sent completely and expires; the
    import arrives in parts within import_max_mb (an old combined file can be large) and
    is refused above it, as no ZIP or without free disk space."""
    mgr = backed
    with pytest.raises(ShellyError, match="No backups stored"):
        await mgr.prepare_backup_store_export()
    await mgr.backup_now(A, "alice")
    await mgr.backup_now(B, "alice")
    prepared = await mgr.prepare_backup_store_export()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_backup_store_export("0" * 32, "3.15.0")
    path, _name = await mgr.build_backup_store_export(prepared["token"], "3.15.0")
    data = path.read_bytes()
    path.unlink()
    path, _name = await mgr.build_backup_store_export(prepared["token"], "3.15.0")  # another request: own file
    path.unlink()
    assert len(backup_events(mgr, "store_exported")) == 1
    mgr.backup_store_export_sent(prepared["token"])
    path, _name = await mgr.build_backup_store_export(prepared["token"], "3.15.0")  # its last request
    path.unlink()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_backup_store_export(prepared["token"], "3.15.0")
    monkeypatch.setattr(manager_transfer, "EXPORT_TTL_S", 0)
    prepared = await mgr.prepare_backup_store_export()
    with pytest.raises(ShellyError, match="expired"):
        await mgr.build_backup_store_export(prepared["token"], "3.15.0")

    monkeypatch.setattr(manager_transfer, "PART_MAX", 1024)
    answers, transfer = [], None
    for offset in range(0, len(data), 1024):
        part = data[offset : offset + 1024]
        answer = await mgr.stage_backup_store_import_part(chunks(part), len(part), len(data), offset, transfer)
        transfer = answer.get("transfer")
        answers.append(answer)
    assert len(answers) > 2 and answers[0]["received"] == 1024 and "token" in answers[-1]
    assert not mgr._receiving
    with pytest.raises(ShellyError, match="interrupted"):
        await mgr.stage_backup_store_import_part(chunks(data[1024:2048]), 1024, len(data), 1024, "0" * 32)
    with pytest.raises(ValueError, match="Invalid part"):
        await mgr.stage_backup_store_import_part(chunks(b"x" * 1025), 1025, len(data), 0, None)
    mgr.import_max = 1000
    with pytest.raises(ValueError, match="maximum import size"):
        await mgr.stage_backup_store_import_part(chunks(b"x" * 1001), 1001, 1001, 0, None)
    with pytest.raises(ValueError, match="no ZIP"):
        await mgr.stage_backup_store_import_part(chunks(b"x" * 500), 500, 500, 0, None)
    with pytest.raises(ValueError, match="Empty"):
        await mgr.stage_backup_store_import_part(chunks(b""), 0, 0, 0, None)
    monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 0)
    with pytest.raises(ShellyError, match="free disk space"):
        await mgr.stage_backup_store_import_part(chunks(b"x" * 500), 500, 500, 0, None)
    with pytest.raises(ShellyError, match="free disk space"):
        await mgr.prepare_backup_store_export()
    assert not any(p.name.startswith(manager_transfer.BACKUP_IMPORT_PREFIX) for p in data_paths.FW_DIR.iterdir())


async def test_unreadable_backup_is_left_out_of_the_export(backed, net, shellys, monkeypatch):
    """A stored backup that cannot be read is left out of the backup export (warning); the
    log entry counts only the device backups the file holds."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    await mgr.backup_now(B, "alice")
    for entry in mgr.backups.entries:  # both counted as device backups
        entry["kind"] = backup_store.KIND_NATIVE
    real = mgr.backups.sealed_copy

    def sealed_copy(entry, key, salt):
        if entry["id"] == first["id"]:
            raise BackupError("damaged")
        return real(entry, key, salt)

    monkeypatch.setattr(mgr.backups, "sealed_copy", sealed_copy)
    data, _password, _ = await backup_export_bytes(mgr)
    assert len(manifest_of(data)[0]["backups"]) == 1
    event = backup_events(mgr, "store_exported")[-1]
    assert event["damaged"] == 1 and event["backups"] == 1 and event["severity"] == "warning"
    assert event["native_backups"] == 1


async def test_backup_import_counts_files_that_cannot_be_written(backed, net, shellys, monkeypatch):
    """A backup whose file cannot be written at the import is counted as damaged (warning),
    never as already stored."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(B, "alice")
    data, password, _ = await backup_export_bytes(mgr)
    mgr.delete_backup(first["id"], True, "alice")
    mgr.delete_backup(second["id"], True, "alice")
    real = mgr.backups._store_file

    def store_file(meta, data, kept, imported):
        if meta["id"] == first["id"]:
            raise BackupError("The backup could not be written: disk full")
        return real(meta, data, kept, imported)

    monkeypatch.setattr(mgr.backups, "_store_file", store_file)
    token = await stage_backups(mgr, data)
    await mgr.check_backup_store_import(token, password)
    counts = await mgr.confirm_backup_store_import(token, "bob")
    assert counts == {"backups": 1, "same": 0, "damaged": 1, "files_skipped": 0}
    assert [e["id"] for e in mgr.backups.entries] == [second["id"]]
    assert backup_events(mgr, "store_imported")[-1]["severity"] == "warning"


async def test_backup_import_counts_two_files_of_one_backup(backed, net, shellys, monkeypatch):
    """Backup import: two files whose sealed backups have the same ID but other content –
    one is stored, the other counted as damaged; it never replaces the stored file."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(B, "alice")
    data, password, _ = await backup_export_bytes(mgr)
    mgr.delete_backup(first["id"], True, "alice")
    mgr.delete_backup(second["id"], True, "alice")
    real = backup_store.clean_imported

    def same_id(meta, content):
        return {**real(meta, content), "id": first["id"]}

    monkeypatch.setattr(backup_store, "clean_imported", same_id)
    token = await stage_backups(mgr, data)
    await mgr.check_backup_store_import(token, password)
    counts = await mgr.confirm_backup_store_import(token, "bob")
    assert counts == {"backups": 1, "same": 0, "damaged": 1, "files_skipped": 0}
    (entry,) = mgr.backups.entries
    meta, _data = mgr.backups.load(entry["id"])
    assert meta["mac"] == entry["mac"] and meta["id"] == entry["id"] == first["id"]


async def test_backup_import_skips_a_backup_nested_too_deeply(backed, net, shellys, monkeypatch):
    """Backup import: one backup whose content is nested too deeply is counted as damaged,
    the others are stored."""
    mgr = backed
    first = await mgr.backup_now(A, "alice")
    second = await mgr.backup_now(B, "alice")
    data, password, _ = await backup_export_bytes(mgr)
    mgr.delete_backup(first["id"], True, "alice")
    mgr.delete_backup(second["id"], True, "alice")
    real = shelly_backup.digest

    def digest(gen, content):
        if content.get("config", {}).get("sys", {}).get("device", {}).get("mac") == "AABBCC00000A":
            raise RecursionError
        return real(gen, content)

    monkeypatch.setattr(shelly_backup, "digest", digest)
    token = await stage_backups(mgr, data)
    await mgr.check_backup_store_import(token, password)
    counts = await mgr.confirm_backup_store_import(token, "bob")
    assert counts == {"backups": 1, "same": 0, "damaged": 1, "files_skipped": 0}
    assert [e["id"] for e in mgr.backups.entries] == [second["id"]]


# ---------------------------------------------------------------- API


async def test_http_backup_store_export_and_import(backed, net, shellys, monkeypatch):
    """Backup export (password once, download with the security headers, refused once sent – no
    time after a complete transfer here) and import in parts – CSRF on every write and every part,
    binary parts only, the size limits of import_max_mb and PART_MAX, acknowledged; the password and
    the settings never appear in the state or the log."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    mgr = backed
    await mgr.backup_now(A, "alice")
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    binary = {**hdr, "Content-Type": "application/octet-stream"}
    try:
        assert (await c.post("/api/backups/store/export", json={})).status == 403
        r = await c.post("/api/backups/store/export", json={}, headers=hdr)
        prepared = await r.json()
        assert r.status == 200 and prepared["backups"] == 1 and len(prepared["password"]) == 24
        assert set(prepared) == {"token", "password", "backups", "native_backups", "size", "filename", "expires_in"}
        assert (await c.get("/api/backups/store/export/zz")).status == 404
        r = await c.get(f"/api/backups/store/export/{prepared['token']}")
        data = await r.read()
        assert r.status == 200 and r.headers["Content-Type"] == "application/zip"
        assert prepared["filename"] in r.headers["Content-Disposition"] and "default-src 'none'" in r.headers[
            "Content-Security-Policy"]
        assert (await c.get(f"/api/backups/store/export/{prepared['token']}")).status == 409  # sent: used up
        mgr.delete_backup(mgr.backups.entries[0]["id"], True, "alice")

        r = await c.post("/api/backups/store/import", data=data, headers={**binary, "X-CSRF-Token": "x"})
        assert r.status == 403
        r = await c.post("/api/backups/store/import", json={}, headers=hdr)
        assert r.status == 415
        half = len(data) // 2
        first = {**binary, "X-Upload-Total": str(len(data)), "X-Upload-Offset": "0"}
        r = await c.post("/api/backups/store/import", data=data[:half], headers=first)
        transfer = (await r.json())["transfer"]
        second = {**first, "X-Upload-Offset": str(half), "X-Upload-Transfer": transfer, "X-CSRF-Token": "x"}
        assert (await c.post("/api/backups/store/import", data=data[half:], headers=second)).status == 403
        second["X-CSRF-Token"] = c.csrf
        r = await c.post("/api/backups/store/import", data=data[half:], headers=second)
        assert r.status == 200, await r.text()
        token = (await r.json())["token"]
        r = await c.post("/api/backups/store/import/check", json={"token": token, "password": "wrong"}, headers=hdr)
        assert r.status == 400 and "password" in await r.text()
        r = await c.post(
            "/api/backups/store/import/check", json={"token": token, "password": prepared["password"]}, headers=hdr
        )
        assert r.status == 200 and (await r.json())["backups_new"] == 1
        r = await c.post("/api/backups/store/import/confirm", json={"token": token}, headers=hdr)
        assert r.status == 400  # without "I created this export myself or I trust its source"
        mgr.first_start_open = True  # welcome dialog: the question stays open for the other import
        r = await c.post("/api/backups/store/import/confirm", json={"token": token, "acknowledged": True,
                                                                    "keep_first_start": True}, headers=hdr)
        assert r.status == 200 and (await r.json())["backups"] == 1 and mgr.first_start_open
        assert (await c.post("/api/first-start/skip", json={}, headers=hdr)).status == 200
        assert not mgr.first_start_open and not [e for e in mgr.events.list() if e["kind"] == "setup"]
        blobs = json.dumps(mgr.public_state()) + json.dumps(mgr.events.list())
        assert prepared["password"] not in blobs and "auto-light" not in blobs
        r = await c.post("/api/backups/store/import/cancel", json={"token": token}, headers=hdr)
        assert r.status == 200

        mgr.import_max = 1000
        big = {**binary, "X-Upload-Total": "1001"}
        assert (await c.post("/api/backups/store/import", data=b"x" * 10, headers=big)).status == 413
        mgr.import_max = 100 * 1024 * 1024
        large = b"x" * (manager_transfer.PART_MAX + 1)
        assert (await c.post("/api/backups/store/import", data=large, headers=binary)).status == 413
        mgr.backups.entries.clear()
        assert (await c.post("/api/backups/store/export", json={}, headers=hdr)).status == 409  # no backups
    finally:
        await c.close()


async def test_http_download_status_of_backup_export_and_backup(backed, net, shellys, monkeypatch):
    """Backup export and download of one backup, status routes of their dialogs: waiting after
    the preparation, done after the download (a second request with the used token – no time
    after a complete transfer here – is refused and leaves it, so does a new preparation); a
    replaced token that was not started or an unknown one answers the expired text of its kind
    ("Cache-Control: no-store", GET only, the token form of the download)."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}

    async def status(path):
        r = await c.get(f"{path}/status")
        assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
        return await r.json()

    async def settled(path):
        """Status once it is no longer "sending" (the end is written just after the last byte): max 2 s."""
        answer = await status(path)
        for _ in range(100):
            if answer["state"] != "sending":
                break
            await asyncio.sleep(0.02)
            answer = await status(path)
        return answer

    try:
        waiting, done = {"state": "waiting", "message": ""}, {"state": "done", "message": ""}
        for prepare, base, expired in (
            ("/api/backups/store/export", "/api/backups/store/export", manager_transfer.EXPORT_EXPIRED),
            (f"/api/backups/{backup['id']}/download", "/api/backups/download", manager_backups.DOWNLOAD_EXPIRED),
        ):
            token = (await (await c.post(prepare, json={}, headers=hdr)).json())["token"]
            assert await status(f"{base}/{token}") == waiting, base
            assert await status(f"{base}/{'0' * 32}") == {"state": "failed", "message": expired}
            assert (await c.get(f"{base}/zz/status")).status == 404
            assert (await c.head(f"{base}/{token}/status")).status == 405
            r = await c.get(f"{base}/{token}")
            assert r.status == 200 and len(await r.read()) > 0
            assert await settled(f"{base}/{token}") == done
            assert (await c.get(f"{base}/{token}")).status == 409
            assert await status(f"{base}/{token}") == done
            newer = (await (await c.post(prepare, json={}, headers=hdr)).json())["token"]
            assert await status(f"{base}/{token}") == done  # a new preparation leaves a started download
            newest = (await (await c.post(prepare, json={}, headers=hdr)).json())["token"]
            assert await status(f"{base}/{newer}") == {"state": "failed", "message": expired}  # replaced, not started
            assert await status(f"{base}/{newest}") == waiting
    finally:
        await c.close()


async def test_http_download_status_names_why_it_failed(backed, net, shellys, monkeypatch):
    """Backup export and download of one backup, status routes: a refused backup export answers
    its reason, an unexpected error of its build (a real one: the target folder is missing) the
    hint to the app log, never a path; a download of one backup whose time ran out in the manager
    answers the expired text as the end of that download."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}

    async def status(path):
        return await (await c.get(f"{path}/status")).json()

    try:
        base = "/api/backups/store/export"
        token = (await (await c.post(base, json={}, headers=hdr)).json())["token"]
        free_space = type(mgr)._free_space
        monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 0)
        assert (await c.get(f"{base}/{token}")).status == 409
        assert await status(f"{base}/{token}") == {"state": "failed", "message": manager_transfer.EXPORT_NO_SPACE}
        monkeypatch.setattr(type(mgr), "_free_space", free_space)
        monkeypatch.setattr(manager_transfer, "EXPORT_PREFIX", "missing-folder/export-")
        token = (await (await c.post(base, json={}, headers=hdr)).json())["token"]
        r = await c.get(f"{base}/{token}")
        assert r.status == 500 and "missing-folder" not in await r.text()
        assert await status(f"{base}/{token}") == {"state": "failed", "message": web_base.EXPORT_FAILED}
        token = (await (await c.post(f"/api/backups/{backup['id']}/download", json={}, headers=hdr)).json())["token"]
        mgr._backup_download.drop()  # its time is up in the manager
        assert (await c.get(f"/api/backups/download/{token}")).status == 409
        assert await status(f"/api/backups/download/{token}") == {
            "state": "failed", "message": manager_backups.DOWNLOAD_EXPIRED}
    finally:
        await c.close()


@pytest.mark.parametrize("server", [helpers.AppServer, TestServer], ids=["write-fails", "handler-cancelled"])
async def test_backup_export_broken_off_while_sending(backed, net, shellys, server):
    """Backup export dialog: a browser that breaks the transfer off ends the status as "Transfer
    interrupted" and the temporary file is deleted. The real export is padded to a size far
    above the socket buffers (backups alone are small), so the connection closes mid-file."""
    mgr = backed
    await mgr.backup_now(A, "alice")
    build = mgr.build_backup_store_export

    async def padded(token, app_version):
        path, filename = await build(token, app_version)
        with path.open("ab") as handle:
            handle.write(os.urandom(32 * 1024 * 1024))
        return path, filename

    mgr.build_backup_store_export = padded
    base = "/api/backups/store/export"
    async with TestClient(server(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as c:
        c.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', await (await c.get("/")).text()).group(1)
        token = (await (await c.post(base, json={}, headers={"X-CSRF-Token": c.csrf})).json())["token"]
        r = await c.get(f"{base}/{token}")
        assert r.status == 200 and len(await r.content.readexactly(4096)) == 4096
        assert (await (await c.get(f"{base}/{token}/status")).json())["state"] == "sending"
        r.close()  # the connection is closed with most of the file unread
        async with asyncio.timeout(10):
            while (answer := await (await c.get(f"{base}/{token}/status")).json())["state"] == "sending":
                await asyncio.sleep(0.05)
        assert answer == {"state": "interrupted", "message": web_base.TRANSFER_INTERRUPTED}
        assert not any(p.name.startswith(manager_transfer.EXPORT_PREFIX) for p in data_paths.FW_DIR.iterdir())


PADDING = 16 * 1024 * 1024  # bytes far above the socket buffers (a transfer reset in the middle of it)


async def test_backup_downloads_asked_for_again(backed, net, shellys):
    """Backup export and download of one backup, the Home Assistant app on Android: its WebView reads
    the head of the answer and resets the connection (RST) while the server waits for room in its full
    send buffer, the download manager asks for the link again – that request gets the whole file (the
    export: its own, with the same password), the status goes interrupted -> done; the last request of
    the token, within DOWNLOAD_GRACE_S, gets the whole file again and leaves it done, and a request after
    it is refused with the expired text. Real transport with a raw socket client, handlers not cancelled (as in
    main.start_site); the export is padded and the file of the backup replaced by a large one after its
    preparation, as both are far smaller than the socket buffers otherwise."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    build = mgr.build_backup_store_export

    async def padded(token, app_version):
        path, filename = await build(token, app_version)
        with path.open("ab") as handle:
            handle.write(os.urandom(PADDING))
        return path, filename

    mgr.build_backup_store_export = padded
    interrupted = {"state": "interrupted", "message": web_base.TRANSFER_INTERRUPTED}
    done = {"state": "done", "message": ""}
    async with TestClient(helpers.AppServer(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as c:
        c.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', await (await c.get("/")).text()).group(1)
        hdr = {"X-CSRF-Token": c.csrf}

        async def status(path):
            """Status of path once it is no longer "sending" (max 10 s)."""
            async with asyncio.timeout(10):
                while (answer := await (await c.get(f"{path}/status")).json())["state"] == "sending":
                    await asyncio.sleep(0.05)
            return answer

        prepared = await (await c.post("/api/backups/store/export", json={}, headers=hdr)).json()
        path = f"/api/backups/store/export/{prepared['token']}"
        assert (await helpers.reset_after_head(c, path)).startswith(b"HTTP/1.1 200 ")
        assert await status(path) == interrupted
        r = await c.get(path)  # the download manager
        data = await r.read()
        assert r.status == 200 and len(data) == int(r.headers["Content-Length"])
        assert await status(path) == done
        r = await c.get(path)  # each request builds its own export: its length may differ by a few bytes
        again = await r.read()
        assert r.status == 200 and len(again) == int(r.headers["Content-Length"]) and await status(path) == done
        r = await c.get(path)
        assert r.status == 409 and await r.text() == manager_transfer.EXPORT_EXPIRED and await status(path) == done
        assert len(backup_events(mgr, "store_exported")) == 1
        with zipfile.ZipFile(io.BytesIO(data[:-PADDING])) as archive:  # the export before the padding
            assert archive.testzip() is None and any(n.endswith(".sfmb") for n in archive.namelist())

        prepared = await (await c.post(f"/api/backups/{backup['id']}/download", json={}, headers=hdr)).json()
        blob = os.urandom(PADDING)
        mgr._backup_download.payload["blob"] = blob
        path = f"/api/backups/download/{prepared['token']}"
        assert (await helpers.reset_after_head(c, path)).startswith(b"HTTP/1.1 200 ")
        assert await status(path) == interrupted
        r = await c.get(path)
        assert r.status == 200 and await r.read() == blob
        assert await status(path) == done
        r = await c.get(path)
        assert r.status == 200 and await r.read() == blob and await status(path) == done
        r = await c.get(path)
        assert r.status == 409 and await r.text() == manager_backups.DOWNLOAD_EXPIRED and await status(path) == done
        assert len(backup_events(mgr, "downloaded")) == 1


async def test_backup_downloads_served_again_shortly_after_a_complete_transfer(backed, net, shellys, monkeypatch):
    """Backup export and download of one backup, Home Assistant's Ingress proxy (it reads an answer of
    up to about 4 MB completely before it passes it on, so the request the WebView of its Android app
    broke off arrives complete): after a complete transfer of the small file the token serves its
    remaining requests DOWNLOAD_GRACE_S more – each gets a valid file (the export its own ZIP, the
    backup the same file), the status stays done, one event –, DOWNLOAD_REQUESTS at most; once that
    time is over a request is refused with the expired text of its kind. Real transport."""
    mgr = backed
    backup = await mgr.backup_now(A, "alice")
    done = {"state": "done", "message": ""}
    async with TestClient(helpers.AppServer(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1"))) as c:
        c.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', await (await c.get("/")).text()).group(1)
        hdr = {"X-CSRF-Token": c.csrf}

        async def status(path):
            """Status of path once it is no longer "sending" (max 10 s)."""
            async with asyncio.timeout(10):
                while (answer := await (await c.get(f"{path}/status")).json())["state"] == "sending":
                    await asyncio.sleep(0.05)
            return answer

        def valid_export(data):
            """The answer is a complete backup export."""
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return archive.testzip() is None and any(n.endswith(".sfmb") for n in archive.namelist())

        kinds = (
            ("/api/backups/store/export", "/api/backups/store/export", manager_transfer.EXPORT_EXPIRED,
             lambda: mgr._backup_store_export, "store_exported"),
            (f"/api/backups/{backup['id']}/download", "/api/backups/download", manager_backups.DOWNLOAD_EXPIRED,
             lambda: mgr._backup_download, "downloaded"),
        )  # fmt: skip
        for prepare, base, expired, _slot, event in kinds:
            path = f"{base}/{(await (await c.post(prepare, json={}, headers=hdr)).json())['token']}"
            r = await c.get(path)
            first = await r.read()
            assert r.status == 200 and await status(path) == done, base
            for _ in range(manager_core.DOWNLOAD_REQUESTS - 1):  # the download manager, within DOWNLOAD_GRACE_S
                r = await c.get(path)
                data = await r.read()
                assert r.status == 200 and await status(path) == done, base
                assert valid_export(data) if event == "store_exported" else data == first
            r = await c.get(path)
            assert r.status == 409 and await r.text() == expired and await status(path) == done  # requests used up
            assert len(backup_events(mgr, event)) == 1
        monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0.2)
        for prepare, base, expired, slot, _event in kinds:
            path = f"{base}/{(await (await c.post(prepare, json={}, headers=hdr)).json())['token']}"
            r = await c.get(path)
            assert r.status == 200 and len(await r.read()) > 0 and await status(path) == done, base
            async with asyncio.timeout(10):  # the time after the complete transfer is over: the token is dropped
                while slot().payload is not None:
                    await asyncio.sleep(0.05)
            r = await c.get(path)
            assert r.status == 409 and await r.text() == expired and await status(path) == done, base


async def test_http_backups(backed, net, shellys, monkeypatch):
    """The API of the backups: lists, backup, keep, download (no time after a complete transfer
    here), import, preview, restore and delete – with the CSRF and confirmation rules of the other
    write requests."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    mgr = backed
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    try:
        assert (await c.post(f"/api/devices/{A}/backup", json={})).status == 403
        r = await c.post(f"/api/devices/{A}/backup", json={}, headers=hdr)
        backup = (await r.json())["backup"]
        assert r.status == 200 and backup["reason"] == "manual"
        listed = await (await c.get("/api/backups")).json()
        kitchen = next(d for d in listed["devices"] if d["id"] == A)
        assert listed["keep"] == 10 and kitchen["backups"][0]["id"] == backup["id"]
        assert "AABBCC" not in json.dumps(listed)
        bid = backup["id"]
        assert (await c.post(f"/api/backups/{'0' * 16}/keep", json={"kept": True}, headers=hdr)).status == 404
        assert (await c.post("/api/backups/nope/delete", json={"confirm": True}, headers=hdr)).status == 404
        assert (await c.post(f"/api/backups/{bid}/keep", json={"kept": "yes"}, headers=hdr)).status == 400
        r = await c.post(f"/api/backups/{bid}/keep", json={"kept": True}, headers=hdr)
        assert (await r.json())["backup"]["kept"] is True
        r = await c.post(f"/api/backups/{bid}/download", json={}, headers=hdr)
        prepared = await r.json()
        assert set(prepared) == {"token", "password", "filename", "size", "expires_in"}
        r = await c.get(f"/api/backups/download/{prepared['token']}")
        content = await r.read()
        assert r.status == 200 and prepared["filename"] in r.headers["Content-Disposition"]
        assert r.headers["Content-Security-Policy"] and len(content) == prepared["size"]
        assert (await c.get(f"/api/backups/download/{prepared['token']}")).status == 409
        assert (await c.get("/api/backups/download/x")).status == 404
        binary = {**hdr, "Content-Type": "application/octet-stream"}
        assert (await c.post(f"/api/devices/{A}/backups/import", json={}, headers=hdr)).status == 415
        r = await c.post(f"/api/devices/{A}/backups/import", data=b"junk" * 50, headers=binary)
        assert r.status == 400 and "no backup of this app" in await r.text()
        r = await c.post(f"/api/devices/{A}/backups/import", data=content, headers=binary)
        token = (await r.json())["token"]
        r = await c.post("/api/backups/import/check", json={"token": token, "password": "WRONG"}, headers=hdr)
        assert r.status == 400 and "Wrong password" in await r.text()
        r = await c.post(
            "/api/backups/import/check", json={"token": token, "password": prepared["password"]}, headers=hdr
        )
        assert (await r.json())["known"] is True
        assert (await c.post("/api/backups/import/confirm", json={"token": token}, headers=hdr)).status == 409
        assert (await c.post("/api/backups/import/cancel", json={"token": token}, headers=hdr)).status == 200
        fake(shellys, net, A).config["switch:0"]["initial_state"] = "on"
        r = await c.post(f"/api/backups/{bid}/preview", json={}, headers=hdr)
        assert [len(p["rows"]) for p in (await r.json())["parts"]] == [1, 0, 0, 0, 0]
        body = {"parts": ["settings"]}
        r = await c.post(f"/api/backups/{bid}/restore", json=body, headers=hdr)
        assert r.status == 400 and await r.text() == "Confirmation incomplete"
        r = await c.post(f"/api/backups/{bid}/restore", json={"parts": ["network"], "confirm": True}, headers=hdr)
        assert r.status == 400 and "not confirmed" in await r.text()
        r = await c.post(f"/api/backups/{bid}/restore", json={**body, "confirm": True}, headers=hdr)
        assert (await r.json()) == {"started": True}
        for _ in range(200):
            await asyncio.sleep(0.01)
            if mgr.restore_job["finished"]:
                break
        state = await (await c.get("/api/state")).json()
        assert state["restore"]["result"]["parts"][0]["open"] == [] and state["backups_rev"] >= 2
        assert (await c.post("/api/backups/restore/clear", json={}, headers=hdr)).status == 200
        r = await c.post("/api/backups/run", json={"devices": [B, C]}, headers=hdr)
        assert (await r.json()) == {"started": True, "total": 2}
        for _ in range(200):
            await asyncio.sleep(0.01)
            if mgr.backup_job["finished"]:
                break
        assert (await c.post("/api/backups/run", json={"devices": []}, headers=hdr)).status == 400
        assert (await c.post("/api/backups/run/clear", json={}, headers=hdr)).status == 200
        assert (await c.post(f"/api/backups/{bid}/delete", json={}, headers=hdr)).status == 400
        assert (await c.post(f"/api/backups/{bid}/delete", json={"confirm": True}, headers=hdr)).status == 200
        assert (await c.post(f"/api/backups/{bid}/preview", json={}, headers=hdr)).status == 404
    finally:
        await c.close()


# ---------------------------------------------------------------- Log mark and check severity


async def test_error_mark_of_the_log_and_unreachable_devices(mgr, net):
    """The mark of the newest error entry (the red dot of the Logs tab) moves only with an
    error; a device that should answer and does not is an error of the check, a
    sleeping battery device a warning."""
    assert mgr.events.latest("error") == 0
    await mgr.scan()
    assert mgr.events.latest() > 0 and mgr.public_state()["log_latest_error"] == 0
    net.asleep.update({A, C})
    mgr.devices[C]["battery"] = True
    await mgr.scan()
    findings = {f["device"]: f["severity"] for f in mgr.events.entries[-1]["findings"]}
    assert findings["Kitchen"] == "error" and findings["Garage"] == "warning"
    assert mgr.events.entries[-1]["severity"] == "error" and mgr.devices[A]["error_level"] == "error"
    mark = mgr.events.latest("error")
    assert mark == mgr.events.latest() == mgr.public_state()["log_latest_error"]
    mgr.events.add("setting", device="x")
    assert mgr.events.latest("error") == mark < mgr.events.latest()
    assert manager_backups.NONE_ASLEEP == "asleep"


# ---------------------------------------------------------------- Comparison after an update


def test_after_update_splits_changed_and_new_settings():
    """Changed values, settings the backup did not have and settings the firmware removed
    are listed apart; counters such as sys.cfg_rev are never compared; scripts that ran
    before and stopped are named."""
    before = FakeShelly()
    now = FakeShelly()
    now.config["switch:0"]["initial_state"] = "restore_last"
    now.config["switch:0"]["reverse"] = False  # new field of the firmware
    now.config["sys"]["cfg_rev"] = 9
    del now.config["mqtt"]["server"]
    data_before = {"config": before.config, "scripts": [{"id": 1, "name": "a", "running": True}, {"id": 2, "name": "b", "running": True}]}
    data_now = {"config": now.config, "scripts": [{"id": 1, "name": "a", "running": True}, {"id": 2, "name": "b", "running": False}]}
    result = shelly_backup.after_update(2, data_before, data_now)
    assert result["changed"] == [{"key": "switch:0 · initial_state", "before": "off", "now": "restore_last"}]
    assert result["new"] == [{"key": "switch:0 · reverse", "value": "false"}]
    # mqtt is still reported, only its field is not: the firmware removed it
    assert result["gone"] == [{"key": "mqtt · server", "before": "–"}]
    assert (result["changed_count"], result["new_count"], result["gone_count"]) == (1, 1, 1)
    assert result["scripts"] == {"before": 2, "again": 1, "stopped": ["b"]}


def test_after_update_names_fields_the_firmware_removed():
    """A field missing after the update while its component is still reported counts as
    removed by the firmware (ble.enable and ble.observer since Gen2+ 1.5.0/2.0.0, access of
    virtual components) and not as a change; a whole missing component does."""
    before = FakeShelly()
    before.config["ble"] = {"enable": True, "rpc": {"enable": True}, "observer": {"enable": False}}
    before.config["boolean:200"] = {"id": 200, "name": "x", "access": "*"}
    now = FakeShelly()
    now.config["ble"] = {"rpc": {"enable": True}}
    now.config["boolean:200"] = {"id": 200, "name": "x"}
    del now.config["input:0"]
    result = shelly_backup.after_update(2, {"config": before.config}, {"config": now.config})
    assert result["gone"] == [
        {"key": "ble · enable", "before": "true"},
        {"key": "ble · observer.enable", "before": "false"},
        {"key": "boolean:200 · access", "before": "*"},
    ]
    assert result["changed"] == [
        {"key": "input:0 · id", "before": "0", "now": "–"},
        {"key": "input:0 · type", "before": "switch", "now": "–"},
    ]
    assert (result["changed_count"], result["new_count"], result["gone_count"]) == (2, 0, 3)


def test_after_update_of_a_gen1_device():
    """Gen1: the settings are compared, there are no scripts. A field missing in a channel
    or in /settings that is still reported was removed by the firmware; a missing channel
    is a change."""
    before = {
        "settings": {"relays": [{"default_state": "off", "auto_on": 0}, {"default_state": "off"}],
                     "mode": "relay", "led_status_disable": False},
        "actions": None,
    }  # fmt: skip
    now = {"settings": {"relays": [{"default_state": "on", "schedule": False}], "mode": "relay"}, "actions": None}
    result = shelly_backup.after_update(1, before, now)
    assert result["changed"] == [
        {"key": "relays.0 · default_state", "before": "off", "now": "on"},
        {"key": "relays.1 · default_state", "before": "off", "now": "–"},
    ]
    assert result["new"] == [{"key": "relays.0 · schedule", "value": "false"}]
    assert result["gone"] == [
        {"key": "led_status_disable", "before": "false"},
        {"key": "relays.0 · auto_on", "before": "0"},
    ]
    assert result["scripts"] == {"before": 0, "again": 0, "stopped": []}


def test_after_update_of_a_gen1_device_that_dropped_an_object():
    """Gen1: a whole object of /settings the device no longer reports (here mqtt) while it still
    reports /settings was removed by the firmware – removed fields, no change (only a channel that
    is no longer reported counts as changed)."""
    before = {"settings": {"mqtt": {"enable": False, "keep_alive": 60}, "mode": "relay"}, "actions": None}
    now = {"settings": {"mode": "relay"}, "actions": None}
    result = shelly_backup.after_update(1, before, now)
    assert result["changed"] == [] and result["changed_count"] == 0
    assert result["gone"] == [{"key": "mqtt · enable", "before": "false"}, {"key": "mqtt · keep_alive", "before": "60"}]


async def test_comparison_of_an_update_that_only_removed_fields(net, shellys, monkeypatch, quick_install):
    """Fields the firmware removed are kept and counted, but raise no warning; the log
    names neither them nor their values."""
    mgr = manager_with(net, shellys, backup_before_install=True)
    fake(shellys, net, A).config["mqtt"]["user"] = "user-x7"

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")
        shellys[origin].config["mqtt"].pop("user")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    after = mgr.devices[A]["after_update"]
    assert after["gone"] == [{"key": "mqtt · user", "before": "user-x7"}] and after["gone_count"] == 1
    assert after["changed"] == [] and after["changed_count"] == 0
    entry = backup_events(mgr, "compared")[-1]
    assert (entry["severity"], entry["gone_fields"], entry["changed"]) == ("success", 1, 0)
    assert "changed_keys" not in entry and "user-x7" not in json.dumps(entry)


async def test_comparison_after_a_confirmed_update(net, shellys, monkeypatch, quick_install):
    """A confirmed update with a backup right before it: the device is read again and the
    result is kept on the device (state, log) until its next check; without the option
    there is no comparison."""
    mgr = manager_with(net, shellys, backup_before_install=True)

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")
        fake_device = shellys[origin]
        fake_device.config["switch:0"]["initial_state"] = "on"
        fake_device.config["switch:0"]["reverse"] = False
        fake_device.scripts[1]["running"] = False

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    after = mgr.devices[A]["after_update"]
    assert after["changed"] == [{"key": "switch:0 · initial_state", "before": "off", "now": "on"}]
    assert after["new"] == [{"key": "switch:0 · reverse", "value": "false"}]
    assert after["scripts"] == {"before": 1, "again": 0, "stopped": ["auto-light.js"]}
    assert after["from_version"] == "1.4.0" and after["to_version"] == mgr.devices[A]["version"] and after["backup_at"]
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == A)
    assert view["after_update"]["changed_count"] == 1
    entry = backup_events(mgr, "compared")[-1]
    assert (entry["severity"], entry["changed"], entry["scripts_stopped"]) == ("warning", 1, ["auto-light.js"])
    # The log names the changed settings only, never their values
    assert entry["changed_keys"] == ["switch:0 · initial_state"]
    assert "changed_rows" not in entry and "off" not in json.dumps(entry)
    # "Seen" removes the line below the firmware; the comparison stays until the next check
    assert mgr.after_update_seen(A) is True and mgr.devices[A]["after_update"]["seen"] is True
    assert mgr.after_update_seen(B) is False
    # The check after an intermediate version keeps the comparison, any other check ends it
    await mgr.check_device(A, trigger="step")
    assert mgr.devices[A]["after_update"]["changed_count"] == 1
    await mgr.check_device(A)
    assert "after_update" not in mgr.devices[A]
    plain_mgr = manager_with(net, shellys, backup_before_install=False)
    await plain_mgr.scan()
    assert await plain_mgr.install(C, plain_mgr.devices[C]["sha256"], "alice") is True
    assert "after_update" not in plain_mgr.devices[C]


async def test_comparison_that_cannot_read_the_device(net, shellys, monkeypatch, quick_install):
    """The device does not answer after the update: the result names the error."""
    mgr = manager_with(net, shellys, backup_before_install=True)
    compare = mgr.compare_after_update

    async def down_first(device_id, backup_id, user):
        fake(shellys, net, device_id).down = True
        await compare(device_id, backup_id, user)

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    mgr.compare_after_update = down_first
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    assert "error" in mgr.devices[A]["after_update"]
    assert backup_events(mgr, "compared")[-1]["severity"] == "warning"


async def test_no_comparison_after_a_refused_sign_in(net, shellys, monkeypatch, quick_install):
    """The device refused or blocked a sign-in after the update command: no further signed
    request in this action, so the comparison is not made and names that reason instead."""
    mgr = manager_with(net, shellys, backup_before_install=True)
    compared = []

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")
        mgr._update_step(A, signin_refused=True)  # as a refused read of the running time does

    async def compare(*args):
        compared.append(args)

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    mgr.compare_after_update = compare
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    assert not compared
    assert mgr.devices[A]["after_update"]["error"] == manager_installs.SIGNIN_REFUSED_COMPARISON
    assert backup_events(mgr, "compared")[-1]["severity"] == "warning"


async def test_comparison_with_an_unexpected_error(net, shellys, monkeypatch, quick_install):
    """An unexpected error in the comparison: the update stays confirmed (install returns
    True, the check after an intermediate version still runs) and the error is kept."""
    mgr = manager_with(net, shellys, backup_before_install=True)

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")

    def broken(*_args):
        raise TypeError("odd answer")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    monkeypatch.setattr(shelly_backup, "after_update", broken)
    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    assert "Unexpected error (TypeError" in mgr.devices[A]["after_update"]["error"]
    assert backup_events(mgr, "compared")[-1]["severity"] == "warning"


async def test_comparison_skipped_when_a_new_installation_starts(net, shellys, monkeypatch, quick_install):
    """A new installation of the device starts while the comparison reads it: the old
    comparison writes nothing (no result, no log entry)."""
    mgr = manager_with(net, shellys, backup_before_install=True)
    read = mgr._read_backup

    async def read_then_install(device_id, dev, *args):
        result = await read(device_id, dev, *args)
        mgr.installing.add(device_id)  # the user starts the next installation meanwhile
        return result

    async def trigger(_session, _gen, origin, url, _auth=None):
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.5.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    await mgr.scan()
    ok = mgr.install(A, mgr.devices[A]["sha256"], "alice")
    mgr._read_backup = read_then_install
    assert await ok is True
    assert "after_update" not in mgr.devices[A]
    assert backup_events(mgr, "compared") == []
