"""Device backups (native): the device's own encrypted backup made with Sys.CreateBackup –
detection, creation with restart, the encrypted storage, keys kept in memory until the
result dialog confirms them as saved or stored encrypted (option "Store keys of device
backups"), the fallback to an app backup,
restore, download, schedules and the API.

No connection is opened: the Shellys are in-memory fakes (FakeShelly with native True)."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import aiohttp
import backup_store
import data_paths
import fake_shelly
import manager_backups
import manager_core
import pytest
import shelly
import shelly_backup
import shelly_net
from aiohttp import web
from aiohttp.test_utils import TestServer
from backup_store import BackupError
from conftest import A, B, C
from fake_shelly import NATIVE_KEY, FakeShelly, native_zip
from helpers import OtherShelly, chunks, make_manager, web_client
from shelly import AuthError, CertificateChangedError, DeviceError, ShellyError, UnsupportedError

NEW = "2.2.0"  # first firmware with device backups the app uses


# SHA-256 of the certificates an HTTPS test device presents (the second one: a changed certificate)
CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))
HALL_HTTPS = "https://192.168.1.11:443"
REAL_DEVICE_INFO = shelly.device_info  # the real one: the net fixture replaces it in every test
REAL_DEVICE_RPC = shelly.device_rpc  # the real one: the shellys fixture replaces it


class Shellys(dict):
    """The fakes by "http://<ip>", and origins: (origin, method or path) of every request
    that reached one of them."""

    def __init__(self):
        super().__init__()
        self.origins = []


@pytest.fixture
def shellys(monkeypatch, net):
    """Fake Shellys by IP with short waits; the device requests go to them through the
    rules of the transport (net.reach: an HTTPS device only at its https origin and only
    with its pin – nothing reaches the fake otherwise). origins: (origin, method) of every
    request that reached a fake."""
    devices = Shellys()

    def device_at(origin, what):
        net.reach(origin)
        devices.origins.append((origin, what))
        return devices[f"http://{shelly_net.origin_ip(origin)}"]

    async def rpc(_session, origin, method, params=None, _auth=None):
        return await device_at(origin, method).rpc(method, params)

    async def get(_session, origin, path, _auth=None, params=None):
        if device_at(origin, path).down:
            raise TimeoutError()
        return {}

    async def restart(_session, _gen, origin, _auth=None):
        device_at(origin, "restart").restart()


    monkeypatch.setattr(shelly, "device_rpc", rpc)
    monkeypatch.setattr(shelly, "device_get", get)
    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "RESTART_WAIT_S", 0.2)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.3)
    return devices


@pytest.fixture
def one(shellys):
    """One Gen2+ fake with device backups at the address of the targets."""
    shellys["http://192.168.1.10"] = FakeShelly()
    shellys["http://192.168.1.10"].native = True
    return shellys["http://192.168.1.10"]


def target():
    return shelly_backup.Target(None, 2, "http://192.168.1.10", None)


async def native_manager(net, shellys, **options):
    """A checked manager: Kitchen (A) and Hall (B) run firmware 2.2.0 with device backups,
    Garage (C) runs 1.4.0 (app backups only)."""
    for device_id in (A, B):
        name, ip, _v, _o = net.devices[device_id]
        net.devices[device_id] = (name, ip, NEW, NEW)
    m = make_manager(net, **options)

    async def registry():
        await asyncio.sleep(0)
        return net.registry()

    m._registry = registry
    m.changelogs.refresh = net.refresh
    for device_id, (_name, ip, _v, _o) in net.devices.items():
        device = FakeShelly("AABBCC00000" + device_id[-1].upper())
        device.native = device_id in (A, B)
        shellys[f"http://{ip}"] = device
    await m.scan()
    return m


def fake(shellys, net, device_id):
    return shellys[f"http://{net.devices[device_id][1]}"]


async def finished(job_of):
    for _ in range(300):
        await asyncio.sleep(0.01)
        if job_of()["finished"]:
            return job_of()
    raise AssertionError("not finished")


def written_files():
    """Everything the app wrote to its data folder (state, log, keys, backups)."""
    return b"".join(p.read_bytes() for p in data_paths.DATA_DIR.rglob("*") if p.is_file())


# ---------------------------------------------------------------- Device side (shelly_backup)


def test_native_capable_and_key():
    """Gen2+ with firmware 2.2.0 or later and no battery; the key is printable and short."""
    assert shelly_backup.native_capable(2, "2.2.0", False) and shelly_backup.native_capable(2, "2.2.1", False)
    assert shelly_backup.native_capable(3, "2.3.0-beta1", None)
    for gen, version, battery in ((1, "2.2.0", False), (2, "2.1.8", False), (2, "2.2.0", True), (2, None, False)):
        assert not shelly_backup.native_capable(gen, version, battery)
    assert shelly_backup.native_key("  abc-123 ") == "abc-123"
    for bad in (None, "", " ", "x" * 129, "a\nb", 42):
        with pytest.raises(ValueError, match="Enter the key"):
            shelly_backup.native_key(bad)


async def test_native_detection(one):
    """Only a device that lists Sys.CreateBackup has device backups."""
    assert await shelly_backup.native_supported(target())
    one.native = False
    assert not await shelly_backup.native_supported(target())


async def test_native_create_restarts_waits_and_downloads(one, monkeypatch):
    """Encrypted always; restart, new backup reported, download in blocks."""
    monkeypatch.setattr(shelly_backup, "NATIVE_BLOCK", 100)
    steps = []
    archive, key = await shelly_backup.native_create(target(), steps.append)
    assert one.native_params == [{"encrypt": True}] and one.restarts == 1
    assert key == NATIVE_KEY and archive == one.backup and len(archive) > 100
    assert steps == ["create", "restart", "wait", "download"]
    assert one.calls.count("Sys.DownloadBackup") == -(-len(archive) // 100)


async def test_native_download_accepts_short_blocks_up_to_a_number_of_requests(one, monkeypatch):
    """Device backups, download: a device that answers with blocks of one byte is read while
    the backup fits NATIVE_READS requests and stopped beyond, without endless requests."""
    answer = one.native_rpc

    def one_byte(method, params):
        if method == "Sys.DownloadBackup":
            params = {**params, "len": 1}
        return answer(method, params)

    monkeypatch.setattr(one, "native_rpc", one_byte)
    one.backup = bytes(range(40))
    monkeypatch.setattr(shelly_backup, "NATIVE_READS", 40)
    assert await shelly_backup.native_download(target()) == one.backup
    one.calls.clear()
    monkeypatch.setattr(shelly_backup, "NATIVE_READS", 39)
    with pytest.raises(ShellyError, match="too many parts"):
        await shelly_backup.native_download(target())
    assert one.calls.count("Sys.DownloadBackup") == 39


async def test_native_create_reports_what_went_wrong(one, monkeypatch):
    """An error of the device, no new backup after the restart, a device that does not
    come back – nothing is returned."""
    one.native_error = "no space"
    with pytest.raises(ShellyError, match="could not create the backup .no space"):
        await shelly_backup.native_create(target(), lambda _s: None)
    one.native_error = None
    one.native_stuck = True
    with pytest.raises(ShellyError, match="restarted but reported no new backup"):
        await shelly_backup.native_create(target(), lambda _s: None)
    one.native_stuck = False
    gone = one.restart

    def restart():
        gone()
        one.down = True

    monkeypatch.setattr(one, "restart", restart)
    with pytest.raises(ShellyError, match=shelly_backup.NATIVE_GONE):
        await shelly_backup.native_create(target(), lambda _s: None)


async def test_unencrypted_device_backup_is_refused(one, net, shellys, tmp_path):
    """A device backup that is not encrypted (it holds the Wi-Fi password in clear) is
    never returned, stored, uploaded, imported or offered for download."""
    one.native_plain = True
    with pytest.raises(ShellyError, match="not encrypted"):
        await shelly_backup.native_create(target(), lambda _s: None)
    assert not shelly_backup.native_encrypted(native_zip(encrypted=False))
    assert not shelly_backup.native_encrypted(b"PK\x03\x04 no zip")
    one.manifest["encrypt"] = False
    with pytest.raises(ShellyError, match="not encrypted"):
        await shelly_backup.native_upload(target(), native_zip())
    meta = {"id": "0123456789abcdef", "mac": "AABBCC00000A", "gen": 2, "at": 1_700_000_000, "kind": "native"}
    with pytest.raises(BackupError, match="not encrypted"):
        backup_store.clean_imported(meta, backup_store.native_data(native_zip(encrypted=False)))
    # In the manager: nothing is stored, the run reports the refusal
    del shellys["http://192.168.1.10"]
    mgr = await native_manager(net, shellys)
    fake(shellys, net, A).native_plain = True
    ids = mgr.reserve_backup_run([A], "native")
    await mgr.run_backups(ids, "alice")
    result = mgr.backup_job["results"][0]
    assert result["result"] == "refused" and "not encrypted" in result["detail"]
    assert not mgr.backups.of("AABBCC00000A") and mgr.take_run_keys() == []
    # A stored archive that is not encrypted (e.g. from an older store) is neither
    # offered for download nor restored
    entry = mgr.backups.add(
        {"id": "00000000000000aa", "at": 1_700_000_000, "reason": "manual", "kind": "native", "mac": "AABBCC00000A",
         "gen": 2, "device": "Kitchen", "model": "SNSW-001X16EU", "type": "Plus1", "parts": {"settings": True},
         "digest": "d" * 64},
        backup_store.native_data(native_zip(encrypted=False)),
    )  # fmt: skip
    with pytest.raises(ShellyError, match="not encrypted"):
        await mgr.prepare_backup_download(entry["id"], "alice")
    mgr.reserve_restore(entry["id"], None, None, "alice", key=NATIVE_KEY, erase_acknowledged=True)
    await mgr.run_restore()
    assert "not encrypted" in mgr.restore_job["error"] and fake(shellys, net, A).upload == bytearray()


def test_encrypted_device_backup_as_the_device_writes_it(caplog):
    """Encrypted: an unencrypted manifest that says "encrypt": true and only entries with
    the flag of an encrypted entry besides it (AES, compression method 99). Not encrypted:
    the manifest says false, one entry without the flag, nothing but the manifest, no
    manifest or one that cannot be read. A refused archive is logged with the names of its
    entries and their flag, never their content."""
    assert shelly_backup.native_encrypted(native_zip())
    assert shelly_backup.native_encrypted(native_zip(name="MANIFEST"))
    assert shelly_backup.native_encrypted(native_zip(files=("data/", "data/config.bin")))  # empty directory entry
    refused = {
        "manifest says false": native_zip(manifest={"model": "SNSW-001X16EU", "encrypt": False}),
        "encrypt not a boolean": native_zip(manifest={"encrypt": "true"}),
        "entry without the flag": native_zip(plain=("data/fs.bin",)),
        "nothing encrypted": native_zip(encrypted=False),
        "only the manifest": native_zip(files=()),
        "no manifest": native_zip(manifest=False),
        "manifest no JSON": native_zip(manifest=b"encrypt: true"),
        "manifest a list": native_zip(manifest=b"[true]"),
        "two manifests": native_zip(files=("data/manifest.json", "data/config.bin")),
        "no ZIP": b"PK\x03\x04 no zip",
    }
    for what, archive in refused.items():
        assert not shelly_backup.native_encrypted(archive), what
    caplog.set_level("WARNING", logger="sfm.backups")
    assert not shelly_backup.native_refused(native_zip(), "Kitchen: download") and not caplog.records
    assert shelly_backup.native_refused(refused["entry without the flag"], "Kitchen: download")
    text = caplog.records[-1].getMessage()
    assert text == (
        "Kitchen: download: device backup refused as not encrypted; entries: manifest.json (plain), "
        "data/config.bin (encrypted), data/fs.bin (plain)"
    )
    assert shelly_backup.native_refused(b"junk", "Kitchen: import") and caplog.records[-1].getMessage().endswith(
        "entries: no ZIP archive"
    )
    # a device name from an imported file cannot add a line of its own to the log
    forged = "x\n2026-12-04 10:00:00 INFO (MainThread) [sfm.ui] Backup restored: import"
    assert shelly_backup.native_refused(b"junk", forged)
    text = caplog.records[-1].getMessage()
    assert "\n" not in text and "\r" not in text and text.startswith("x2026-12-04 10:00:00 INFO")


def test_store_kind_and_native_import():
    """Every entry has a kind ("app" when missing: older backups); an imported device
    backup gets its digest from the archive."""
    meta = {"id": "0123456789abcdef", "mac": "AABBCC00000A", "gen": 2, "at": 1_700_000_000}
    assert backup_store.clean_meta(dict(meta))["kind"] == "app"
    assert backup_store.clean_meta({**meta, "kind": "other"})["kind"] == "app"
    archive = native_zip()
    clean = backup_store.clean_imported({**meta, "kind": "native"}, backup_store.native_data(archive))
    assert clean["kind"] == "native" and clean["digest"] == backup_store.native_digest(archive)
    assert backup_store.native_archive(backup_store.native_data(archive)) == archive
    for bad in ({}, {"native": ""}, {"native": "%%%"}):
        with pytest.raises(BackupError):
            backup_store.native_archive(bad)


def test_imported_device_backup_has_the_size_limit_of_the_download(monkeypatch):
    """A device backup inside a backup file or export may be as large as one read from a
    device (NATIVE_MAX), not larger."""
    meta = {"id": "0123456789abcdef", "mac": "AABBCC00000A", "gen": 2, "at": 1_700_000_000, "kind": "native"}
    archive = native_zip()
    monkeypatch.setattr(shelly_backup, "NATIVE_MAX", len(archive))
    assert backup_store.clean_imported(dict(meta), backup_store.native_data(archive))["kind"] == "native"
    monkeypatch.setattr(shelly_backup, "NATIVE_MAX", len(archive) - 1)
    with pytest.raises(BackupError, match="too large for this app"):
        backup_store.clean_imported(dict(meta), backup_store.native_data(archive))


# ---------------------------------------------------------------- Manager: backups and keys


async def test_detection_at_the_check_and_in_the_state(net, shellys):
    """The check asks a device once per firmware whether it can make a device backup."""
    mgr = await native_manager(net, shellys)
    assert [mgr.native_support(mgr.devices[d]) for d in (A, B, C)] == [True, True, False]
    fake(shellys, net, B).native = False
    del mgr.devices[B]["native_backup"]
    await mgr.check_device(B)
    assert mgr.native_support(mgr.devices[B]) is False
    calls = fake(shellys, net, A).calls.count("Shelly.ListMethods")
    await mgr.check_device(A)
    assert fake(shellys, net, A).calls.count("Shelly.ListMethods") == calls  # known for this firmware
    state = mgr.public_state()
    assert state["backup_keys_store"] is False and state["backup_native_parallel"] == 1
    assert {d["id"]: d["native_backup"] for d in state["devices"]}[A] is True


async def test_method_lost_during_a_run_is_noted_until_the_device_is_asked_again(net, shellys, monkeypatch):
    """The device loses Sys.CreateBackup between the question of the run and its turn: no
    restart, an app backup instead (FALLBACK_UNSUPPORTED, shown without steps of a device
    backup), and the saved record says so (the default configuration keeps its own). The next
    check asks for the methods again, also with an unchanged version, and from then on once
    per firmware."""
    mgr = await native_manager(net, shellys)
    kitchen = fake(shellys, net, A)
    default_config = dict(mgr.devices[A]["default_config"])
    ask = shelly_backup.native_supported

    async def lost_after_the_question(at):
        supported = await ask(at)
        kitchen.native = False
        return supported

    monkeypatch.setattr(shelly_backup, "native_supported", lost_after_the_question)
    await mgr.run_backups(mgr.reserve_backup_run([A], "native"), "alice")
    result = mgr.backup_job["results"][0]
    assert result["result"] == manager_backups.RESULT_STORED and result["severity"] == "warning"
    assert (result["kind"], result["fallback"]) == ("app", manager_backups.FALLBACK_UNSUPPORTED)
    assert [e["kind"] for e in mgr.backups.of("AABBCC00000A")] == ["app"] and "backup_failed" not in mgr.devices[A]
    assert mgr.backup_job["fallbacks"] == {A: manager_backups.FALLBACK_UNSUPPORTED} and not mgr.backup_job["steps"]
    assert mgr.backup_job["keys"] == 0
    assert mgr.native_support(mgr.devices[A]) is False and kitchen.restarts == 0
    assert mgr.devices[A]["default_config"] == default_config
    assert json.loads(data_paths.STATE_FILE.read_text())["devices"][A]["native_backup"]["ok"] is False
    lists = kitchen.calls.count("Shelly.ListMethods")
    kitchen.native = True
    for _ in range(2):
        await mgr.check_device(A)
        assert mgr.devices[A]["version"] == NEW and mgr.native_support(mgr.devices[A]) is True
        assert kitchen.calls.count("Shelly.ListMethods") == lists + 1


async def test_app_backup_after_a_lost_method_can_fail_too(net, shellys, monkeypatch):
    """The app backup made instead of a device backup whose method is gone fails: the device
    ends "not stored" with that error, the run goes on."""
    mgr = await native_manager(net, shellys)

    async def gone(*_args):
        raise shelly_backup.MethodGoneError(shelly_backup.NATIVE_UNSUPPORTED)

    async def fails(_target):
        raise ShellyError("The device reported no settings")

    monkeypatch.setattr(shelly_backup, "native_create", gone)
    monkeypatch.setattr(shelly_backup, "read", fails)
    await mgr.run_backups(mgr.reserve_backup_run([A], "native"), "alice")
    result = mgr.backup_job["results"][0]
    assert result["result"] == manager_backups.RESULT_REFUSED and result["detail"] == "The device reported no settings"
    assert mgr.devices[A]["backup_failed"]["message"] == "The device reported no settings"
    assert not mgr.backups.entries and A not in mgr.restarting


@pytest.mark.parametrize("error", [
    DeviceError("Device reports: Resource unavailable (code -114)", -114, "Resource unavailable"),
    AuthError("Password required or wrong"),
    UnsupportedError("Not supported by this device"),
    TimeoutError(),
], ids=["unavailable", "password", "other-method-unknown", "timeout"])
async def test_other_errors_keep_the_support_of_device_backups(net, shellys, monkeypatch, error):
    """Any other error of a device backup leaves the record of the device alone (UnsupportedError:
    the answer to another request than Sys.CreateBackup)."""
    mgr = await native_manager(net, shellys)

    async def fails(*_args):
        raise error

    monkeypatch.setattr(shelly_backup, "native_create", fails)
    await mgr.run_backups(mgr.reserve_backup_run([A], "native"), "alice")
    assert mgr.backup_job["results"][0]["result"] != manager_backups.RESULT_STORED
    assert mgr.devices[A]["native_backup"] == {"version": NEW, "ok": True}


async def test_run_of_device_backups_with_fallback_and_keys_kept_until_saved(net, shellys):
    """A device that cannot make a device backup gets an app backup (warning); the key is
    written nowhere – the archive is stored encrypted. It can be fetched again until the
    result dialog confirms it as saved; meanwhile no new run starts and nothing else
    forgets the run."""
    mgr = await native_manager(net, shellys)
    with pytest.raises(ValueError):
        mgr.reserve_backup_run([A], "zip")
    ids = mgr.reserve_backup_run([A, C], "native")
    assert mgr.backup_job["device"] is None and mgr.backup_job["keys_stored"] is False
    await mgr.run_backups(ids, "alice")
    results = {r["device"]: r for r in mgr.backup_job["results"]}
    assert results["Kitchen"]["kind"] == "native" and results["Kitchen"]["severity"] == "success"
    assert results["Garage"]["kind"] == "app" and results["Garage"]["fallback"] == "unsupported"
    assert results["Garage"]["severity"] == "warning" and mgr.backup_job["keys"] == 1
    assert fake(shellys, net, C).restarts == 0 and fake(shellys, net, A).restarts == 1
    assert mgr.backup_job["fallbacks"] == {C: "unsupported"} and mgr.backup_job["steps"] == {}
    run = mgr.events.entries[-1]
    assert run["result"] == "2 stored (1 device backups, 1 app backups)" and run["type"] == "native"
    native = mgr.backups.of("AABBCC00000A")[0]
    assert native["kind"] == "native" and native["size"] > 0
    view = mgr.backups_view()
    kitchen = next(d for d in view["devices"] if d["id"] == A)
    assert kitchen["native"] is True and kitchen["backups"][0]["kind"] == "native"
    assert kitchen["backups"][0]["key"] is False and view["keys_stored"] is False
    mgr.save()
    assert NATIVE_KEY.encode() not in written_files() and b"manifest.json" not in written_files()
    assert NATIVE_KEY not in json.dumps(mgr.public_state())
    assert mgr.take_run_keys() == [{"id": A, "device": "Kitchen", "key": NATIVE_KEY}]
    assert mgr.take_run_keys() == [{"id": A, "device": "Kitchen", "key": NATIVE_KEY}] and mgr.backup_job["keys"] == 1
    with pytest.raises(ShellyError, match="not saved yet"):
        mgr.clear_backup_run()
    with pytest.raises(ShellyError, match="not saved yet"):
        mgr.reserve_backup_run([A], "native")
    with pytest.raises(ShellyError, match="not saved yet"):
        mgr.reserve_backup_run([C], "app")
    assert mgr.backup_job["keys"] == 1 and len(mgr.take_run_keys()) == 1
    mgr.clear_backup_run(keys_saved=True)
    assert mgr.backup_job is None and mgr._run_keys == []
    mgr.reserve_backup_run([C], "app")


async def test_keys_are_not_taken_before_the_run_ends(net, shellys):
    mgr = await native_manager(net, shellys)
    mgr.reserve_backup_run([A], "native")
    with pytest.raises(ShellyError, match="not finished"):
        mgr.take_run_keys()


async def test_battery_and_gen1_fall_back_without_restart(net, shellys, monkeypatch):
    """A device that gets an app backup instead is named in the run's fallbacks before its
    app backup starts and never shows a step of a device backup."""
    mgr = await native_manager(net, shellys)
    mgr.devices[B]["battery"] = True
    ids = mgr.reserve_backup_run([B], "native")
    assert mgr.backup_job["fallbacks"] == {}
    seen = []
    app_backup = mgr._backup

    async def backup(*args, **kwargs):
        seen.append((dict(mgr.backup_job["fallbacks"]), dict(mgr.backup_job["steps"])))
        return await app_backup(*args, **kwargs)

    monkeypatch.setattr(mgr, "_backup", backup)
    await mgr.run_backups(ids, "alice")
    assert seen == [({B: "battery"}, {})] and mgr.backup_job["steps"] == {}
    assert mgr.backup_job["results"][0]["fallback"] == "battery" and fake(shellys, net, B).restarts == 0
    assert mgr.backup_job["device"] == "Hall"


async def test_stored_keys_show_key_and_switching_the_option_off(net, shellys):
    """With the option on the key is stored encrypted, "Show key" returns it (logged without
    the key); switching it off deletes every key and is logged with the count."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    ids = mgr.reserve_backup_run([A, B], "native")
    assert mgr.backup_job["keys_stored"] is True
    await mgr.run_backups(ids, "alice")
    assert mgr.backup_job["keys"] == 0 and mgr.take_run_keys() == []
    bid = mgr.backups.of("AABBCC00000A")[0]["id"]
    assert mgr.backup_keys.get(bid) == NATIVE_KEY
    raw = data_paths.BACKUP_KEYS_FILE.read_bytes()
    assert NATIVE_KEY.encode() not in raw and oct(data_paths.BACKUP_KEYS_FILE.stat().st_mode & 0o777) == "0o600"
    assert mgr._entry_view(mgr.backups.get(bid))["key"] is True
    assert mgr.show_backup_key(bid, "alice") == NATIVE_KEY
    shown = mgr.events.entries[-1]
    assert shown["event"] == "key_shown" and NATIVE_KEY not in json.dumps(mgr.events.entries)
    mgr.delete_backup(mgr.backups.of("AABBCC00000B")[0]["id"], True, "alice")
    assert len(mgr.backup_keys.entries) == 1
    await mgr.save_options({"backup_keys_store": False}, "alice")
    assert not mgr.backup_keys.entries and not mgr.backup_keys.has(bid)
    deleted = [e for e in mgr.events.entries if e.get("event") == "keys_deleted"]
    assert deleted[-1]["count"] == 1
    with pytest.raises(ShellyError, match="No key"):
        mgr.show_backup_key(bid, "alice")


async def test_stored_keys_of_the_backup_export(net, shellys):
    """"Show stored keys" of the backup export: every stored key of a device backup in the
    store by device name, newest first, logged with the count only; app backups, keys of
    deleted backups and keys while the option is off are never listed."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    ids = mgr.reserve_backup_run([A, B, C], "native")
    await mgr.run_backups(ids, "alice")
    mgr.clear_backup_run(keys_saved=True)
    ids = mgr.reserve_backup_run([A], "native")
    await mgr.run_backups(ids, "alice")
    kitchen = [b["id"] for b in mgr.backups.of("AABBCC00000A")]
    hall = mgr.backups.of("AABBCC00000B")[0]
    mgr.devices[B]["name"] = "Attic"  # rows carry the name of the listed device
    keys = mgr.stored_backup_keys("alice")
    assert [(k["device"], k["id"]) for k in keys] == [("Attic", hall["id"]), ("Kitchen", kitchen[0]), ("Kitchen", kitchen[1])]
    assert all(k["key"] == NATIVE_KEY for k in keys) and keys[0]["at"] == hall["at"]
    shown = mgr.events.entries[-1]
    assert shown["event"] == "keys_shown" and shown["count"] == 3 and NATIVE_KEY not in json.dumps(mgr.events.entries)
    await mgr.backup_now(C, "alice")  # app backups (also the fallback of C) are no device backups
    prepared = await mgr.prepare_backup_store_export("alice")
    assert prepared["native_backups"] == 3 and prepared["backups"] == 5
    path, _name = await mgr.build_backup_store_export(prepared["token"], "3.15.0")
    assert NATIVE_KEY.encode() not in path.read_bytes()  # a key never travels with the export
    path.unlink()
    mgr.delete_backup(hall["id"], True, "alice")
    assert [k["id"] for k in mgr.stored_backup_keys("alice")] == kitchen
    await mgr.save_options({"backup_keys_store": False}, "alice")
    count = len(mgr.events.entries)
    assert mgr.stored_backup_keys("alice") == [] and len(mgr.events.entries) == count


async def test_key_that_cannot_be_stored_discards_the_backup(net, shellys, monkeypatch):
    mgr = await native_manager(net, shellys, backup_keys_store=True)

    def broken(*_a):
        raise ShellyError("disk full")

    monkeypatch.setattr(mgr.backup_keys, "store", broken)
    ids = mgr.reserve_backup_run([A], "native")
    await mgr.run_backups(ids, "alice")
    assert mgr.backup_job["results"][0]["result"] == "refused" and not mgr.backups.of("AABBCC00000A")


async def test_an_unreadable_file_of_stored_keys_is_never_overwritten(net, shellys):
    """Stored keys: a file that cannot be read at the start is left as it is – a device backup
    whose key would be stored is refused and discarded (the keys in the file are not replaced
    by an empty list); switching the option off empties it, as the option asks."""
    data_paths.BACKUP_KEYS_FILE.write_text("{broken")
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    ids = mgr.reserve_backup_run([A], "native")
    await mgr.run_backups(ids, "alice")
    assert mgr.backup_job["results"][0]["result"] == "refused" and not mgr.backups.of("AABBCC00000A")
    assert data_paths.BACKUP_KEYS_FILE.read_text() == "{broken" and not mgr.backup_keys.entries
    await mgr.save_options({"backup_keys_store": False}, "alice")
    assert json.loads(data_paths.BACKUP_KEYS_FILE.read_text()) == {}


async def test_device_waiting_for_its_turn_is_checked_again_before_its_restart(net, shellys, monkeypatch):
    """One device backup at a time: work that started on a waiting device (here Reload
    Device Info) refuses its device backup when its turn comes – it is never restarted
    under that work; the same for a password action and a restart already running."""
    mgr = await native_manager(net, shellys, backup_native_parallel=1)
    create = shelly_backup.native_create
    first = []

    async def busy_meanwhile(target, step):
        first.append(net.at_ip(shelly_net.origin_ip(target.origin)))
        other = B if first[0] == A else A
        if len(first) == 1:
            mgr.reloading.add(other)  # started while the device waits for its turn
        return await create(target, step)

    monkeypatch.setattr(shelly_backup, "native_create", busy_meanwhile)
    ids = mgr.reserve_backup_run([A, B], "native")
    await mgr.run_backups(ids, "alice")
    other = B if first[0] == A else A
    results = {r["id"]: r for r in mgr.backup_job["results"]}
    assert results[first[0]]["kind"] == "native" and results[other]["result"] == "refused"
    assert results[other]["detail"] == manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RELOADING]
    assert fake(shellys, net, other).restarts == 0 and first == [first[0]]
    mgr.reloading.clear()
    mgr.clear_backup_run(keys_saved=True)
    mgr.password_actions[A] = 1
    ended = asyncio.Event()
    mgr.restarting[B] = ended  # a restart from the app: its entry stays untouched
    ids = mgr.reserve_backup_run([A, B], "native")
    await mgr.run_backups(ids, "alice")
    assert {r["result"] for r in mgr.backup_job["results"]} == {"refused"}
    assert mgr.restarting[B] is ended and fake(shellys, net, A).restarts == (1 if first[0] == A else 0)


async def test_schedule_run_stops_its_device_backups_once_the_keys_are_off(net, shellys, monkeypatch):
    """Store keys of device backups switched off during a schedule run of device backups:
    the backup of the running device is not stored (its key would be lost) and the devices
    still waiting are refused without a restart; no key comes back."""
    mgr = await native_manager(net, shellys, backup_keys_store=True, backup_native_parallel=1)
    item = mgr.create_schedule({"name": "Device backup", "action": "backup", "backup_type": "native",
                                "time": "03:30", "repeat": {"kind": "daily"}, "devices": [A, B], "pause": 0}, "alice")
    create = shelly_backup.native_create

    async def option_off_meanwhile(target, step):
        found = await create(target, step)
        await mgr.save_options({"backup_keys_store": False}, "alice")
        return found

    monkeypatch.setattr(shelly_backup, "native_create", option_off_meanwhile)
    mgr.reserve_schedule_run(item["id"])
    await mgr.run_schedule_now(item["id"], "alice")
    assert not mgr.backups.of("AABBCC00000A") and not mgr.backups.of("AABBCC00000B")
    assert fake(shellys, net, A).restarts + fake(shellys, net, B).restarts == 1
    assert mgr.schedules[0]["paused"] == "keys" and not mgr.backup_keys.entries
    assert "0 stored" in mgr.events.entries[-1]["result"]


# ---------------------------------------------------------------- Manager: restore and download


async def make_native(mgr, device_id=A):
    ids = mgr.reserve_backup_run([device_id], "native")
    await mgr.run_backups(ids, "alice")
    keys = mgr.take_run_keys()
    mgr.clear_backup_run(keys_saved=True)
    return mgr.backups.of("AABBCC00000" + device_id[-1].upper())[0], keys


async def test_restore_of_a_device_backup(net, shellys):
    """Check list, the erase confirmation and the key; app backup "Before restore", upload,
    Sys.RestoreBackup with the key, wait for the device."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    device = fake(shellys, net, A)
    preview = await mgr.preview_restore(entry["id"])
    assert preview["native"] is True and preview["key_stored"] is False and preview["same_device"] is True
    assert preview["supported"] is True and preview["reachable"] is True and "other" not in preview
    with pytest.raises(ValueError, match="not confirmed"):
        mgr.reserve_restore(entry["id"], None, None, "alice", key=NATIVE_KEY)
    with pytest.raises(ValueError, match="Enter the key"):
        mgr.reserve_restore(entry["id"], None, None, "alice", erase_acknowledged=True)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    assert mgr.restore_job["steps"] == ["backup", "upload", "restore", "wait"]
    assert NATIVE_KEY not in json.dumps(mgr.restore_view())
    await mgr.run_restore()
    job = mgr.restore_job
    assert job["error"] is None and job["result"]["native"] is True and job["result"]["confirmed"] is True
    assert device.restored == [NATIVE_KEY] and bytes(device.upload) == device.backup
    assert mgr.backups.of("AABBCC00000A")[0]["reason"] == "restore" and mgr._restore_key is None
    restored = mgr.events.entries[-1]
    assert restored["event"] == "restored" and restored["type"] == "native"
    assert NATIVE_KEY.encode() not in written_files()


async def test_restore_goes_only_to_the_chosen_device_not_to_another_one_at_its_address(net, shellys, monkeypatch):
    """Another Shelly of the same model answers at the address of the chosen device (e.g. the
    address went to another device): the preview refuses it (for the preselected own device as
    refusal, with the choice of targets), the restore stops before anything reaches it – no
    "Before restore" under its MAC address, no upload, no restore."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    other = FakeShelly("AABBCC0000FF")
    other.native = True
    shellys["http://192.168.1.10"] = other
    info_of = shelly.device_info

    async def replaced(*args, **kwargs):
        info = await info_of(*args, **kwargs)
        return {**info, "mac": "AABBCC0000FF"} if "192.168.1.10" in args[1] else info

    monkeypatch.setattr(shelly, "device_info", replaced)
    preview = await mgr.preview_restore(entry["id"])
    assert preview["refusal"] == manager_backups.TARGET_FOREIGN and preview["device"]["id"] == A
    assert [x["id"] for x in preview["targets"]] == [A, B] and "same_device" not in preview
    with pytest.raises(ShellyError, match="Another device answers at the address of this device"):
        await mgr.preview_restore(entry["id"], A)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    await mgr.run_restore()
    assert mgr.restore_job["error"] == "Another device answers at the address – nothing was restored"
    assert other.restored == [] and not other.upload and not mgr.backups.of("AABBCC0000FF")
    assert mgr.events.entries[-1]["event"] == "restore_failed"


async def test_restore_sends_no_credentials_to_another_device_that_leaves_out_its_firmware(net, shellys, monkeypatch):
    """Another Gen2+ Shelly at the address of the device answers /shelly without app, ver and
    fw_id (the device info would need Shelly.GetDeviceInfo, signed with the stored password)
    and challenges in the realm of the stored password: over the real transport the previews
    of an app backup and of a device backup and both restores stop at its /shelly answer –
    the preview of the app backup names both MAC addresses, the one of the device backup
    refuses the target, the restores fail – and no request carries credentials."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    app = await mgr.backup_now(A, "alice")
    mgr.credentials.store(A, mgr.credentials.candidate(2, "shelly-A", "secret-pw"))
    info = {"id": "shelly-A", "mac": "AABBCC0000FF", "gen": 2, "model": "SNSW-001X16EU", "auth_en": True}
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    async with aiohttp.ClientSession() as session, OtherShelly(info, realm="shelly-A") as other:
        mgr.session = session
        mgr.devices[A]["origin"] = other.origin
        preview = await mgr.preview_restore(app["id"])
        assert preview["other"]["device_mac"] == "AABBCC0000FF" and preview["other"]["backup_mac"] == "AABBCC00000A"
        assert "parts" not in preview
        preview = await mgr.preview_restore(entry["id"])
        assert preview["refusal"] == manager_backups.TARGET_FOREIGN and "same_device" not in preview
        with pytest.raises(ShellyError, match="Another device answers at the address of this device"):
            await mgr.preview_restore(entry["id"], A)
        for backup_id, options in ((app["id"], {}), (entry["id"], {"key": keys[0]["key"], "erase_acknowledged": True})):
            mgr.clear_restore()
            mgr.reserve_restore(backup_id, ["settings"] if not options else None, False if not options else None,
                                "alice", **options)
            await mgr.run_restore()
            assert mgr.restore_job["error"] == manager_backups.OTHER_NOT_RESTORED
            assert mgr.events.entries[-1]["event"] == "restore_failed"
    assert other.requests and not other.signed and {path for _m, path, _h in other.requests} == {"/shelly"}
    assert not mgr.backups.of("AABBCC0000FF")


async def test_device_backup_run_asks_another_shelly_for_nothing_signed(net, shellys, monkeypatch):
    """A device backup of a run ("Back up now" for several devices, schedule) asks the device
    whether it can make one (Shelly.ListMethods, signed) – another Gen2+ Shelly that took the
    address since the last check is refused at its /shelly answer first: over the real
    transport nothing signed reaches it and the device of the run fails with "Another Shelly
    answers at this address – no backup was stored" (its entry keeps its data)."""
    mgr = await native_manager(net, shellys)
    mgr.credentials.store(A, mgr.credentials.candidate(2, "shelly-A", "secret-pw"))
    info = {"id": "shelly-A", "mac": "AABBCC0000FF", "gen": 2, "model": "SNSW-001X16EU", "auth_en": True}
    monkeypatch.setattr(shelly, "device_info", REAL_DEVICE_INFO)
    monkeypatch.setattr(shelly, "device_rpc", REAL_DEVICE_RPC)
    slots, native_slots = asyncio.Semaphore(2), asyncio.Semaphore(1)
    async with aiohttp.ClientSession() as session, OtherShelly(info, realm="shelly-A") as other:
        mgr.session = session
        mgr.devices[A]["origin"] = other.origin
        result, key = await mgr._native_result(A, "manual", None, "alice", slots, native_slots)
    assert result["result"] == manager_backups.RESULT_REFUSED and key is None
    assert result["detail"] == manager_backups.OTHER_SHELLY_NOT_STORED
    assert other.requests == [("GET", "/shelly", None)] and not other.signed
    assert not mgr.backups.of("AABBCC0000FF") and "other_shelly" not in mgr.devices[A]


async def test_preview_names_a_refusal_of_the_own_device_with_the_choice(net, shellys):
    """The preselected own device is busy: the first preview answers with the refusal and the
    targets (the dialog still offers another device); a chosen busy target raises."""
    mgr = await native_manager(net, shellys)
    entry, _keys = await make_native(mgr)
    mgr.reloading.add(A)
    preview = await mgr.preview_restore(entry["id"])
    assert preview["refusal"] == manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RELOADING]
    assert preview["device"]["id"] == A and [x["id"] for x in preview["targets"]] == [A, B]
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RELOADING]):
        await mgr.preview_restore(entry["id"], A)
    assert (await mgr.preview_restore(entry["id"], B))["supported"] is True


async def test_restore_with_a_wrong_key_or_another_model(net, shellys):
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    entry, _keys = await make_native(mgr)
    mgr.reserve_restore(entry["id"], None, None, "alice", key="ignored", erase_acknowledged=True)  # stored key used
    await mgr.run_restore()
    assert mgr.restore_job["error"] is None
    mgr.clear_restore()
    await mgr.save_options({"backup_keys_store": False}, "alice")
    mgr.reserve_restore(entry["id"], None, None, "alice", key="wrong-key", erase_acknowledged=True)
    await mgr.run_restore()
    assert "wrong key" in mgr.restore_job["error"]
    mgr.clear_restore()
    fake(shellys, net, A).manifest["model"] = "S3SW-002P16EU"
    mgr.reserve_restore(entry["id"], None, None, "alice", key=NATIVE_KEY, erase_acknowledged=True)
    await mgr.run_restore()
    assert "another model" in mgr.restore_job["error"]


@pytest.mark.parametrize(("limit", "used"), [(3000, 1536), (1000, None)])
async def test_restore_with_upload_blocks_the_device_refuses_as_too_large(net, shellys, monkeypatch, caplog, limit, used):
    """A device with a request body limit (e.g. a Plug S Gen3) refuses an upload block as too
    large with HTTP 413: the upload starts anew in blocks of half the size until they fit,
    the restore goes on and its log line names the block size. A limit below the smallest
    block stops the restore with the refusal of the device, nothing is restored. The upload
    reaches the fake over the real transport: a local server with the body limit passes
    every block that fits to the fake."""
    larger = fake_shelly.native_zip  # a device backup of several blocks of every size

    def backup(**options):
        return larger(files=tuple(f"data/part{number}.bin" for number in range(24)), **options)

    monkeypatch.setattr(fake_shelly, "native_zip", backup)
    mgr = await native_manager(net, shellys)
    entry, _keys = await make_native(mgr)
    device = fake(shellys, net, A)
    assert len(device.backup) > 6144
    blocks = []

    async def answer(request):
        body = await request.json()
        blocks.append(len(base64.b64decode(body["params"]["data"])))
        if request.content_length > limit:
            return web.Response(status=413, text="Payload Too Large")
        return web.json_response({"id": body["id"], "result": await device.rpc(body["method"], body["params"])})

    app = web.Application()
    app.router.add_post("/rpc", answer)
    over_http = shelly.device_rpc

    async def rpc(session, origin, method, params=None, auth=None):
        if method != "Sys.UploadBackup":
            return await over_http(session, origin, method, params, auth)
        return await shelly._rpc(client, str(server.make_url("")).rstrip("/"), method, params)

    monkeypatch.setattr(shelly, "device_rpc", rpc)
    caplog.set_level("INFO", logger="sfm")
    async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as client:
        mgr.reserve_restore(entry["id"], None, None, "alice", key=NATIVE_KEY, erase_acknowledged=True)
        await mgr.run_restore()
    job = mgr.restore_job
    if used is None:
        assert "Shelly rejected the request (HTTP 413)" in job["error"] and not device.restored
        assert blocks == [6144, 3072, 1536, 768]
        return
    assert job["error"] is None and job["result"]["confirmed"] is True
    assert device.restored == [NATIVE_KEY] and bytes(device.upload) == device.backup
    assert blocks[:2] == [6144, 3072] and set(blocks[2:]) <= {used, len(device.backup) % used}
    lines = [record.getMessage() for record in caplog.records]
    assert any("restore of the device backup" in line and "uploaded in blocks of 1536 bytes" in line for line in lines)


async def test_restore_of_a_device_backup_has_three_outcomes(net, shellys, monkeypatch):
    """Restore of a device backup: confirmed once the restart is seen; not confirmed when the
    command was sent but the device never restarted (it answers all along) or never answered
    again; nothing sent when no connection could be made for the command."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    device = fake(shellys, net, A)

    async def restore():
        mgr.clear_restore()
        mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
        await mgr.run_restore()
        return mgr.restore_job["result"], mgr.events.entries[-1]

    result, logged = await restore()
    assert result["outcome"] == "confirmed" and result["confirmed"] is True and result["lost"] is None
    assert logged["outcome"] == "confirmed" and logged["severity"] == "success" and "error" not in logged
    device.uptime = 5000  # running for a while again
    monkeypatch.setattr(device, "restart", lambda: None)  # the command arrives, the device keeps running
    result, logged = await restore()
    assert result["outcome"] == "unconfirmed" and result["confirmed"] is False and result["lost"] is None
    assert logged["severity"] == "warning" and logged["error"] == shelly_backup.NATIVE_NO_RESTART

    def gone():
        device.down = True

    monkeypatch.setattr(device, "restart", gone)
    result, logged = await restore()
    assert result["outcome"] == "unconfirmed" and result["lost"] == shelly_backup.NATIVE_GONE
    assert logged["severity"] == "error" and logged["error"] == shelly_backup.NATIVE_GONE
    device.down = False
    answer = device.rpc
    restored = list(device.restored)

    async def unreachable(method, params=None):
        if method == "Sys.RestoreBackup":
            key = SimpleNamespace(host="192.168.1.10", port=80, ssl=False)
            raise aiohttp.ClientConnectorError(key, ConnectionRefusedError(111, "Connect call failed"))
        return await answer(method, params)

    monkeypatch.setattr(device, "rpc", unreachable)
    result, logged = await restore()
    assert result["outcome"] == "not_sent" and result["confirmed"] is False and device.restored == restored
    assert logged["severity"] == "error" and logged["error"] == shelly_backup.NATIVE_UNSENT


@pytest.mark.parametrize("error", [
    TimeoutError(),                                     # no answer in time: the device went silent
    aiohttp.ServerDisconnectedError(),                  # the connection closed without an answer
    aiohttp.ClientOSError(104, "Connection reset"),     # any other error: the uptime tells
])
async def test_restore_confirmed_when_the_device_restarts_before_its_answer(monkeypatch, error):
    """Restore of a device backup: the device restarts before it answers Sys.RestoreBackup,
    the command ends only after its time limit, and the device answers again before the first
    request of the wait – confirmed, by the command that went unanswered or by the uptime
    counted from the time the command was sent."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    reboot, back, limit = 0.02, 0.1, 0.3  # seconds after the command: restart, answers again, time limit

    def up():
        return not reboot <= loop.time() - start < back

    async def device_get(_session, _origin, _path, *_args, **_kwargs):
        if not up():
            raise TimeoutError
        return {"gen": 2}

    async def rpc(method, params=None):
        if method == "Sys.RestoreBackup":
            await asyncio.sleep(limit)
            raise error
        assert method == "Sys.GetStatus" and up()
        return {"uptime": loop.time() - start - back, "backup": {}}

    monkeypatch.setattr(shelly, "device_get", device_get)
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0.05)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.03)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.3)
    target = SimpleNamespace(session=None, origin="http://192.168.1.10", gen=2, auth=None, rpc=rpc)
    outcome = await shelly_backup.native_restore(target, NATIVE_KEY, lambda _step: None)
    assert outcome == (shelly_backup.NATIVE_CONFIRMED, True)


def _restore_target(monkeypatch, error, uptime):
    """A device for native_restore: Sys.RestoreBackup raises error, /shelly answers, and
    Sys.GetStatus reports uptime (an exception: raised instead)."""

    async def device_get(_session, _origin, _path, *_args, **_kwargs):
        return {"gen": 2}

    async def rpc(method, params=None):
        if method == "Sys.RestoreBackup":
            raise error
        if isinstance(uptime, Exception):
            raise uptime
        return {"uptime": uptime, "backup": {}}

    monkeypatch.setattr(shelly, "device_get", device_get)
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0.01)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.1)
    return SimpleNamespace(session=None, origin="http://192.168.1.10", gen=2, auth=None, rpc=rpc)


@pytest.mark.parametrize(("error", "uptime", "expected"), [
    (aiohttp.ConnectionTimeoutError(), 86400, shelly_backup.NATIVE_NOT_SENT),   # no connection in time
    (TimeoutError(), 86400, shelly_backup.NATIVE_UNCONFIRMED),                  # slow answer, kept running
    (TimeoutError(), shelly.AuthError("password"), shelly_backup.NATIVE_CONFIRMED),       # no uptime to tell
    (TimeoutError(), 0.0, shelly_backup.NATIVE_CONFIRMED),                      # restarted
])
async def test_restore_without_an_answer_needs_the_uptime(monkeypatch, error, uptime, expected):
    """Restore of a device backup: a command that found no connection within its time limit
    was not sent; one sent without an answer in time is confirmed by a short uptime only, and
    by the missing answer alone once the uptime cannot be asked."""
    target = _restore_target(monkeypatch, error, uptime)
    outcome, _back = await shelly_backup.native_restore(target, NATIVE_KEY, lambda _step: None)
    assert outcome == expected


async def test_restore_needs_the_model_in_the_manifest_of_the_archive(net, shellys, monkeypatch):
    """Restore of a device backup: the manifest of the stored archive is compared with the
    device before the upload – a missing model or app stops it, so does another model."""
    real = fake_shelly.native_zip
    fields = {k: v for k, v in fake_shelly.NATIVE_MANIFEST.items() if k != "app_name"}
    monkeypatch.setattr(fake_shelly, "native_zip", lambda **kw: real(manifest={**fields, "encrypt": True}, **kw))
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    device = fake(shellys, net, A)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    await mgr.run_restore()
    assert mgr.restore_job["error"] == manager_backups.MODEL_UNKNOWN and not device.upload and not device.restored
    other = {**fake_shelly.NATIVE_MANIFEST, "model": "S3SW-002P16EU", "encrypt": True}
    monkeypatch.setattr(fake_shelly, "native_zip", lambda **kw: real(manifest=other, **kw))
    mgr.clear_restore()
    entry, keys = await make_native(mgr)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    await mgr.run_restore()
    assert "another model (S3SW-002P16EU)" in mgr.restore_job["error"] and not device.upload


async def test_device_backup_run_stops_a_device_that_takes_too_long(net, shellys, monkeypatch):
    """Device backups in a run: a device that does not finish within DEVICE_RUN_S ends "not
    stored", no key is waiting, and it no longer counts as restarting."""
    mgr = await native_manager(net, shellys)

    async def endless(*_args):
        await asyncio.sleep(30)

    monkeypatch.setattr(shelly_backup, "native_create", endless)
    monkeypatch.setattr(manager_backups, "DEVICE_RUN_S", 0.2)
    await mgr.run_backups(mgr.reserve_backup_run([A], "native"), "alice")
    (result,) = mgr.backup_job["results"]
    assert result["result"] == "refused" and result["detail"] == manager_backups.DEVICE_RUN_SLOW
    assert mgr.backup_job["keys"] == 0 and A not in mgr.restarting and not mgr.backups.of("AABBCC00000A")


async def test_restore_upload_stops_a_device_that_takes_too_long(net, shellys, monkeypatch):
    """Restore of a device backup: a device that takes the blocks of the upload ever so slowly
    is stopped after DEVICE_RUN_S – the restore fails with its own text (the device answered,
    it was only slow) before Sys.RestoreBackup is sent, and the device is no longer "restoring"."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    device = fake(shellys, net, A)
    answer = device.rpc

    async def slow(method, params=None):
        if method == "Sys.UploadBackup":
            await asyncio.sleep(30)
        return await answer(method, params)

    monkeypatch.setattr(device, "rpc", slow)
    monkeypatch.setattr(manager_backups, "DEVICE_RUN_S", 0.2)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    await mgr.run_restore()
    job = mgr.restore_job
    assert job["finished"] and job["result"] is None and job["error"] == manager_backups.UPLOAD_SLOW
    assert device.restored == [] and A not in mgr.restoring and mgr._restore_key is None
    assert mgr.events.entries[-1]["event"] == "restore_failed"


async def test_restore_of_a_device_backup_to_another_listed_device_of_the_model(net, shellys):
    """The dialog's choice: the own device first, then the listed devices of the model that can
    make device backups (Garage runs an older firmware). Restored to Hall: Hall's app backup
    "Before restore", upload and restore on Hall only, Kitchen untouched, the restored backup
    stays, the log names Hall and the device the backup was made on."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    preview = await mgr.preview_restore(entry["id"])
    assert preview["targets"] == [{"id": A, "name": "Kitchen", "own": True}, {"id": B, "name": "Hall", "own": False}]
    assert preview["device"]["id"] == A and preview["same_device"] is True
    preview = await mgr.preview_restore(entry["id"], B)
    assert preview["device"]["id"] == B and preview["same_device"] is False and preview["supported"] is True
    assert "other" not in preview and preview["reachable"] is True and preview["device"]["version"] == NEW
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True, target=B)
    assert mgr.restore_job["device"] == B and mgr.restore_job["name"] == "Hall" and B in mgr.restoring
    await mgr.run_restore()
    job = mgr.restore_job
    assert job["error"] is None and job["result"]["same_device"] is False and job["result"]["confirmed"] is True
    assert hall.restored == [NATIVE_KEY] and bytes(hall.upload) == kitchen.backup
    assert kitchen.restored == [] and not kitchen.upload
    safety = mgr.backups.of("AABBCC00000B")[0]
    assert safety["reason"] == "restore" and safety["kind"] == "app" and safety["at"] == job["safety"]
    assert [b["id"] for b in mgr.backups.of("AABBCC00000A")] == [entry["id"]] and not mgr.restoring
    restored = mgr.events.entries[-1]
    assert restored["event"] == "restored" and restored["device"] == "Hall" and restored["backup_device"] == "Kitchen"
    assert restored["other_device"] is True and NATIVE_KEY.encode() not in written_files()


async def test_restore_target_is_refused_unless_listed_of_the_model_supported_and_free(net, shellys):
    """Another model, a device without sure device backups, a removed or busy device, an
    unknown ID: refused before anything is sent; an app backup only to its own device; the
    manifest the target reads must name its model too."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    hall = fake(shellys, net, B)
    restore = {"key": keys[0]["key"], "erase_acknowledged": True}
    assert C not in [x["id"] for x in mgr.restore_targets(entry)]  # Garage: firmware without device backups
    for target, text in ((C, "cannot restore a device backup"), ("x" * 32, "listed device"), (["a"], "listed device")):
        with pytest.raises((ShellyError, ValueError), match=text):
            await mgr.preview_restore(entry["id"], target)
        with pytest.raises((ShellyError, ValueError), match=text):
            mgr.reserve_restore(entry["id"], None, None, "alice", target=target, **restore)
    mgr.devices[B]["model"] = "S3SW-002P16EU"
    assert [x["id"] for x in mgr.restore_targets(entry)] == [A]
    with pytest.raises(ShellyError, match="another model"):
        await mgr.preview_restore(entry["id"], B)
    mgr.devices[B]["model"] = "SNSW-001X16EU"
    mgr.devices[B]["removed"] = True
    assert [x["id"] for x in mgr.restore_targets(entry)] == [A]
    with pytest.raises(ShellyError, match="Removed from Home Assistant"):
        mgr.reserve_restore(entry["id"], None, None, "alice", target=B, **restore)
    del mgr.devices[B]["removed"]
    mgr.reloading.add(B)
    assert B in [x["id"] for x in mgr.restore_targets(entry)]  # busy devices are offered; the restore says why not
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RELOADING]):
        await mgr.preview_restore(entry["id"], B)
    with pytest.raises(ShellyError, match=manager_core.BLOCKER_TEXTS[manager_core.BLOCK_RELOADING]):
        mgr.reserve_restore(entry["id"], None, None, "alice", target=B, **restore)
    mgr.reloading.discard(B)
    await mgr.backup_now(C, "alice")
    app = mgr.backups.of("AABBCC00000C")[0]
    with pytest.raises(ValueError, match="only to the device it was made on"):
        await mgr.preview_restore(app["id"], A)
    with pytest.raises(ValueError, match="only to the device it was made on"):
        mgr.reserve_restore(app["id"], ["settings"], None, "alice", target=A)
    assert (await mgr.preview_restore(app["id"], C))["device"]["id"] == C
    hall.manifest["model"] = "S3SW-002P16EU"  # the target reads the archive as made on another model
    mgr.reserve_restore(entry["id"], None, None, "alice", target=B, **restore)
    await mgr.run_restore()
    assert "another model" in mgr.restore_job["error"] and hall.restored == []
    failed = mgr.events.entries[-1]
    assert failed["event"] == "restore_failed" and failed["device"] == "Hall" and failed["backup_device"] == "Kitchen"


async def test_device_backup_of_a_device_no_longer_listed_goes_to_a_chosen_device(net, shellys):
    """Its own device is gone: the check list waits for a target (no default), the restore
    without one is refused; the chosen device of the model gets it."""
    mgr = await native_manager(net, shellys)
    entry, keys = await make_native(mgr)
    del mgr.devices[A]
    preview = await mgr.preview_restore(entry["id"])
    assert preview["device"] is None and preview["targets"] == [{"id": B, "name": "Hall", "own": False}]
    with pytest.raises(ValueError, match="Choose the device"):
        mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True, target=B)
    await mgr.run_restore()
    assert mgr.restore_job["error"] is None and fake(shellys, net, B).restored == [NATIVE_KEY]


async def test_restore_to_another_device_follows_its_certificate_and_stored_key(net, shellys):
    """A target reached over HTTPS without a trusted certificate: preview and restore stop
    before anything reaches it (no "Before restore", no upload). With stored keys the stored
    key is used for another target too."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    entry, _keys = await make_native(mgr)
    hall = fake(shellys, net, B)
    net.https[B] = CERT_ONE
    await mgr.check_device(B)
    assert manager_core.needs_review(mgr.devices[B]) and B in [x["id"] for x in mgr.restore_targets(entry)]
    hall.calls.clear()
    with pytest.raises(shelly.CertificateUntrustedError):
        await mgr.preview_restore(entry["id"], B)
    mgr.reserve_restore(entry["id"], None, None, "alice", key="ignored", erase_acknowledged=True, target=B)
    await mgr.run_restore()
    assert shelly.CERT_UNTRUSTED in mgr.restore_job["error"]
    assert not hall.calls and not hall.upload and hall.restored == [] and not mgr.backups.of("AABBCC00000B")
    mgr.clear_restore()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="alice")
    mgr.reserve_restore(entry["id"], None, None, "alice", key="ignored", erase_acknowledged=True, target=B)
    await mgr.run_restore()
    assert mgr.restore_job["error"] is None and hall.restored == [NATIVE_KEY]
    assert mgr.backups.of("AABBCC00000B")[0]["reason"] == "restore"


async def test_download_of_a_device_backup(net, shellys):
    """The archive of the device as it is (no password of this app): the same archive for the
    remaining requests within DOWNLOAD_GRACE_S after it was sent, DOWNLOAD_REQUESTS at most."""
    mgr = await native_manager(net, shellys)
    entry, _keys = await make_native(mgr)
    prepared = await mgr.prepare_backup_download(entry["id"], "alice")
    assert prepared["kind"] == "native" and prepared["key"] is False and "password" not in prepared
    assert prepared["filename"].startswith("device-backup-") and prepared["filename"].endswith(".zip")
    c = await web_client(mgr)
    try:
        r = await c.get(f"/api/backups/download/{prepared['token']}")
        assert r.status == 200 and await r.read() == fake(shellys, net, A).backup
        for _ in range(manager_core.DOWNLOAD_REQUESTS - 1):
            r = await c.get(f"/api/backups/download/{prepared['token']}")
            assert r.status == 200 and await r.read() == fake(shellys, net, A).backup
        assert (await c.get(f"/api/backups/download/{prepared['token']}")).status == 409
    finally:
        await c.close()


# ---------------------------------------------------------------- Schedules


async def test_schedules_of_device_backups_need_stored_keys(net, shellys):
    """Without stored keys no schedule of device backups; switching the option off pauses
    them, saving one again takes the pause off."""
    mgr = await native_manager(net, shellys)
    data = {"name": "Device backup", "action": "backup", "backup_type": "native", "time": "03:30",
            "repeat": {"kind": "daily"}, "devices": [A, C], "pause": 0}  # fmt: skip
    with pytest.raises(ValueError, match="Store keys of device backups"):
        mgr.create_schedule(data, "alice")
    for unknown in ("zip", ["native"], {"type": "native"}):  # also no TypeError for an unhashable value
        with pytest.raises(ValueError, match="Backup type"):
            mgr.create_schedule({**data, "backup_type": unknown}, "alice")
    await mgr.save_options({"backup_keys_store": True}, "alice")
    item = mgr.create_schedule(data, "alice")
    assert item["backup_type"] == "native" and "paused" not in item
    mgr.reserve_schedule_run(item["id"])
    await mgr.run_schedule_now(item["id"], "alice")
    run = mgr.events.entries[-1]
    assert run["kind"] == "schedule" and run["type"] == "native"
    assert run["result"].startswith("2 stored (1 device backups, 1 app backups)")
    assert mgr.schedules[0]["last"]["counts"]["native"] == 1 and mgr.schedules[0]["last"]["severity"] == "warning"
    assert fake(shellys, net, A).restarts == 1 and mgr.backup_keys.entries
    await mgr.save_options({"backup_keys_store": False}, "alice")
    paused = mgr.schedules[0]
    assert paused["on"] is False and paused["paused"] == "keys" and paused["next"] is None
    assert mgr.schedules_view()[0]["paused"] == "keys"
    with pytest.raises(ShellyError, match="No device backup without stored keys"):
        mgr.reserve_schedule_run(item["id"])
    app = mgr.update_schedule(item["id"], {**data, "backup_type": "app"}, "alice")
    assert "paused" not in app and app["backup_type"] == "app"


@pytest.mark.parametrize(("age", "version", "left_out"), [
    (60, "2.2.2", True), (1790, "2.3.0", True), (60, "2.2.2-beta1", True),
    (60, "2.2.1", False), (1810, "2.2.2", False), (None, "2.2.2", False), (True, "2.2.2", False), (-60, "2.2.2", False),
])  # fmt: skip
async def test_schedule_of_device_backups_leaves_out_a_fresh_installation(net, shellys, age, version, left_out):
    """A schedule of device backups leaves out a device with firmware 2.2.2 or later whose
    installation was confirmed less than 30 minutes ago (reason in the log, no app backup
    instead); an unknown time counts as long ago."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    mgr.devices[A]["version"] = version
    if age is not None:
        mgr.devices[A]["installed_at"] = age if age is True else int(time.time()) - age
    item = mgr.create_schedule({"name": "Device backup", "action": "backup", "backup_type": "native", "time": "03:30",
                                "repeat": {"kind": "daily"}, "devices": [A, B], "pause": 0}, "alice")  # fmt: skip
    mgr.reserve_schedule_run(item["id"])
    await mgr.run_schedule_now(item["id"], "alice")
    run = mgr.events.entries[-1]
    assert fake(shellys, net, A).restarts == (0 if left_out else 1) and fake(shellys, net, B).restarts == 1
    assert len(mgr.backups.of("AABBCC00000A")) == (0 if left_out else 1)
    text = "installed less than 30 minutes ago – a device backup would make the new firmware final"
    assert (text in json.dumps(run, ensure_ascii=False)) is left_out


async def test_fresh_installation_keeps_backups_without_a_restart(net, shellys):
    """The rule for a fresh installation holds for device backups of a schedule only: an app
    backup schedule, a battery device (app backup without a restart) and "Back up now" are
    not affected."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    mgr.devices[A].update(version="2.2.2", installed_at=int(time.time()))
    item = {"action": "backup", "devices": [A]}
    assert mgr._targets({**item, "backup_type": "native"})[0] == []
    assert mgr._targets({**item, "backup_type": "app"}) == ([A], [])
    assert mgr._targets({"action": "restart", "devices": [A]}) == ([A], [])
    await mgr.run_backups(mgr.reserve_backup_run([A], "native"), "alice")
    assert mgr.backup_job["results"][0]["kind"] == "native" and fake(shellys, net, A).restarts == 1
    mgr.devices[A]["battery"] = True
    assert mgr._targets({**item, "backup_type": "native"}) == ([A], [])


# ---------------------------------------------------------------- API


async def test_http_device_backup_run_needs_the_confirmation(net, shellys):
    """A run of device backups restarts the devices: without {"confirm": true} 400 and
    nothing starts; app backups need none."""
    mgr = await native_manager(net, shellys)
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    try:
        for confirm in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "true"}):
            r = await c.post("/api/backups/run", json={"devices": [A], "type": "native", **confirm}, headers=hdr)
            assert r.status == 400 and await r.text() == "Confirmation incomplete"
        assert mgr.backup_job is None and fake(shellys, net, A).restarts == 0
        r = await c.post("/api/backups/run", json={"devices": [A], "type": "app"}, headers=hdr)
        assert r.status == 200
        await finished(lambda: mgr.backup_job)
    finally:
        await c.close()


async def test_http_device_backups_and_keys(net, shellys):
    """The keys leave the app only by POST with the CSRF token and are never cached."""
    mgr = await native_manager(net, shellys)
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    try:
        r = await c.post("/api/backups/run", json={"devices": [A], "type": "native", "confirm": True}, headers=hdr)
        assert (await r.json()) == {"started": True, "total": 1}
        await finished(lambda: mgr.backup_job)
        state = await (await c.get("/api/state")).text()
        assert NATIVE_KEY not in state
        assert (await c.post("/api/backups/run/keys", json={})).status == 403
        r = await c.post("/api/backups/run/keys", json={}, headers=hdr)
        assert r.headers["Cache-Control"] == "no-store"
        assert (await r.json())["keys"] == [{"id": A, "device": "Kitchen", "key": NATIVE_KEY}]
        again = await (await c.post("/api/backups/run/keys", json={}, headers=hdr)).json()
        assert again["keys"] == [{"id": A, "device": "Kitchen", "key": NATIVE_KEY}]
        r = await c.post("/api/backups/run/clear", json={}, headers=hdr)
        assert r.status == 409 and "not saved yet" in await r.text() and mgr.backup_job is not None
        assert (await c.post("/api/backups/run/clear", json={"keys_saved": True})).status == 403
        r = await c.post("/api/backups/run/clear", json={"keys_saved": True}, headers=hdr)
        assert r.status == 200 and mgr.backup_job is None
        # Fetched again after the confirmation (e.g. "Try again" in another tab): nothing waits
        r = await c.post("/api/backups/run/keys", json={}, headers=hdr)
        assert r.status == 409 and await r.text() == manager_backups.NO_KEYS_WAITING
        bid = mgr.backups.of("AABBCC00000A")[0]["id"]
        assert (await c.post(f"/api/backups/{bid}/key", json={}, headers=hdr)).status in (400, 409)
        await mgr.save_options({"backup_keys_store": True}, "alice")
        mgr.backup_keys.store(bid, NATIVE_KEY)
        assert (await c.post(f"/api/backups/{bid}/key", json={})).status == 403
        r = await c.post(f"/api/backups/{bid}/key", json={}, headers=hdr)
        assert r.headers["Cache-Control"] == "no-store" and (await r.json()) == {"key": NATIVE_KEY}
        assert (await c.post("/api/backups/keys", json={})).status == 403
        r = await c.post("/api/backups/keys", json={}, headers=hdr)
        assert r.headers["Cache-Control"] == "no-store"
        assert [(k["id"], k["device"], k["key"]) for k in (await r.json())["keys"]] == [(bid, "Kitchen", NATIVE_KEY)]
        too_big = {"x": "y" * (2 * 1024 * 1024)}
        assert (await c.post("/api/backups/keys", json=too_big, headers=hdr)).status == 413
        assert (await c.post("/api/backups/run", json={"devices": [A], "type": "x"}, headers=hdr)).status == 400
        r = await c.post(f"/api/backups/{bid}/restore", json={"confirm": True}, headers=hdr)
        assert r.status == 400 and "not confirmed" in await r.text()
        assert (await c.post(f"/api/backups/{bid}/preview", json={"target": B})).status == 403
        r = await c.post(f"/api/backups/{bid}/preview", json={"target": B}, headers=hdr)
        answer = await r.json()
        assert r.status == 200 and answer["device"]["id"] == B and answer["same_device"] is False
        assert [x["id"] for x in answer["targets"]] == [A, B]
        r = await c.post(f"/api/backups/{bid}/preview", json={"target": C}, headers=hdr)
        assert r.status == 409 and "cannot restore a device backup" in await r.text()
        body = {"confirm": True, "erase_acknowledged": True, "target": B}
        assert (await c.post(f"/api/backups/{bid}/restore", json=body)).status == 403
        assert (await c.post(f"/api/backups/{bid}/restore", json={**body, "target": 7}, headers=hdr)).status == 400
        assert (await c.post(f"/api/backups/{bid}/restore", json=body, headers=hdr)).status == 200
        await finished(lambda: mgr.restore_job)
        assert mgr.restore_job["device"] == B and mgr.restore_job["error"] is None
        assert fake(shellys, net, B).restored == [NATIVE_KEY]
    finally:
        await c.close()


async def test_http_import_of_a_device_zip_with_its_key(net, shellys):
    """Backups API, import of a device ZIP while keys are stored: the raw file to
    /api/devices/{id}/backups/import (CSRF token, binary body), the check without a password,
    then /api/backups/import/confirm hands the key over – an invalid one is a 400 with the
    text of the check and leaves the file staged, a valid one (blanks around it) is stored
    with the backup (key true, never in the answer); an empty one stores none."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    dev = mgr.devices[A]
    fields = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    binary = {**hdr, "Content-Type": "application/octet-stream"}

    async def staged(created):
        """Upload and check one device ZIP over HTTP; returns its token."""
        archive = native_zip(manifest={**fields, "created_at": created}, files=(f"data/{created}.bin",))
        r = await c.post(f"/api/devices/{A}/backups/import", data=archive, headers=binary)
        answer = await r.json()
        assert r.status == 200 and answer["native"] is True and answer["size"] == len(archive)
        r = await c.post("/api/backups/import/check", json={"token": answer["token"], "password": ""}, headers=hdr)
        checked = await r.json()
        assert r.status == 200 and checked["native"] is True and checked["backup"]["reason"] == "uploaded"
        return answer["token"]

    try:
        archive = native_zip(manifest={**fields, "created_at": 1_790_000_000})
        no_csrf = {"Content-Type": "application/octet-stream"}
        assert (await c.post(f"/api/devices/{A}/backups/import", data=archive, headers=no_csrf)).status == 403
        token = await staged(1_790_000_000)
        body = {"token": token, "key": f"  {NATIVE_KEY} "}
        assert (await c.post("/api/backups/import/confirm", json=body)).status == 403
        for bad in ("bad\nkey", 7):
            r = await c.post("/api/backups/import/confirm", json={**body, "key": bad}, headers=hdr)
            assert r.status == 400 and "Enter the key" in await r.text(), bad
        assert mgr.backups.of("AABBCC00000A") == []  # still staged: the valid key below imports it
        r = await c.post("/api/backups/import/confirm", json=body, headers=hdr)
        text = await r.text()
        entry = json.loads(text)["backup"]
        assert r.status == 200 and entry["key"] is True and NATIVE_KEY not in text
        assert mgr.backup_keys.get(entry["id"]) == NATIVE_KEY and entry["reason"] == "uploaded"
        token = await staged(1_790_000_100)
        r = await c.post("/api/backups/import/confirm", json={"token": token, "key": "  "}, headers=hdr)
        entry = (await r.json())["backup"]
        assert r.status == 200 and entry["key"] is False and mgr.backup_keys.get(entry["id"]) is None
    finally:
        await c.close()


# ---------------------------------------------------------------- Devices over HTTPS


async def test_device_backup_of_an_https_device_follows_its_certificate(net, shellys):
    """A Shelly reached over HTTPS: without a trusted certificate nothing is sent (no
    device backup, no restart, no app backup instead) and the presented certificate is
    kept; trusted, the device backup runs over HTTPS only; a changed certificate stops
    backup, preview and restore before anything is sent."""
    mgr = await native_manager(net, shellys)
    hall, dev = fake(shellys, net, B), mgr.devices[B]
    net.https[B] = CERT_ONE  # the Shelly switched to HTTPS (Enhanced Security) after its first check
    await mgr.check_device(B)
    hall.calls.clear()
    assert dev["origin"] == HALL_HTTPS and manager_core.needs_review(dev)
    ids = mgr.reserve_backup_run([B], "native")
    await mgr.run_backups(ids, "alice")
    result = mgr.backup_job["results"][0]
    assert result["result"] == "refused" and shelly.CERT_UNTRUSTED in result["detail"] and "fallback" not in result
    assert not hall.calls and hall.restarts == 0 and not mgr.backups.of("AABBCC00000B")
    assert dev["tls_seen"]["sha256"] == CERT_ONE.hex()
    mgr.clear_backup_run(keys_saved=True)
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="alice")
    shellys.origins.clear()
    ids = mgr.reserve_backup_run([B], "native")
    await mgr.run_backups(ids, "alice")
    assert mgr.backup_job["results"][0]["kind"] == "native" and hall.restarts == 1
    assert {origin for origin, _what in shellys.origins} == {HALL_HTTPS}
    assert {"Shelly.ListMethods", "Sys.CreateBackup", "restart", "Sys.DownloadBackup"} <= {w for _o, w in shellys.origins}
    keys = mgr.take_run_keys()
    mgr.clear_backup_run(keys_saved=True)
    entry = mgr.backups.of("AABBCC00000B")[0]
    net.https[B] = CERT_TWO
    calls = list(hall.calls)
    ids = mgr.reserve_backup_run([B], "native")
    await mgr.run_backups(ids, "alice")
    result = mgr.backup_job["results"][0]
    assert result["result"] == "refused" and shelly.CERT_CHANGED in result["detail"]
    assert hall.calls == calls and hall.restarts == 1 and dev["tls_seen"]["sha256"] == CERT_TWO.hex()
    assert manager_core.cert_state(dev) == manager_core.CERT_STATE_CHANGED
    mgr.clear_backup_run(keys_saved=True)
    preview = await mgr.preview_restore(entry["id"])  # the own device: named as refusal, the choice stays
    assert shelly.CERT_CHANGED in preview["refusal"] and "targets" in preview
    with pytest.raises(CertificateChangedError):
        await mgr.preview_restore(entry["id"], preview["device"]["id"])
    mgr.reserve_restore(entry["id"], None, None, "alice", key=keys[0]["key"], erase_acknowledged=True)
    await mgr.run_restore()
    assert shelly.CERT_CHANGED in mgr.restore_job["error"]
    assert hall.calls == calls and not hall.upload and hall.restored == []


async def test_a_changed_certificate_while_waiting_is_no_silence(one, monkeypatch):
    """A device that comes back from the restart of its device backup (or of a restore) with
    another certificate answers: the wait stops at once with the certificate error instead
    of running out as "did not come back"."""
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 30)
    asked = []

    def changed(*_a):
        asked.append(1)
        raise CertificateChangedError(shelly.CERT_CHANGED, presented=CERT_TWO)

    original = one.native_rpc

    def status(method, params):
        if method == "Sys.GetStatus" and one.restarts:
            changed()
        return original(method, params)

    monkeypatch.setattr(one, "native_rpc", status)
    with pytest.raises(CertificateChangedError):
        await shelly_backup.native_create(target(), lambda _s: None)
    assert asked == [1]

    async def get(*_a, **_k):
        changed()

    monkeypatch.setattr(shelly, "device_get", get)
    with pytest.raises(CertificateChangedError):
        await shelly_backup.native_restore(target(), NATIVE_KEY, lambda _s: None)
    assert asked == [1, 1]


# ---------------------------------------------------------------- Manager: import of a device ZIP


async def stage_zip(mgr, archive, device_id=A):
    """Stage a device backup (ZIP file) for an import into the device's backups."""
    staged = await mgr.stage_backup_import(device_id, chunks(archive), len(archive))
    assert staged["native"] is True and staged["size"] == len(archive)
    return staged["token"]


async def test_import_of_a_device_zip_is_assigned_to_the_device(net, shellys):
    """A device ZIP needs no password: it is checked (encrypted, model and app of the device,
    not stored yet), assigned to the device of the dialog with reason "uploaded", its firmware
    and time from the manifest, and stored as imported and kept; the same file again is known."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    archive = native_zip(manifest={**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"],
                                   "fw_ver": "1.7.5", "encrypt": True, "created_at": 1_790_000_000})  # fmt: skip
    token = await stage_zip(mgr, archive)
    checked = await mgr.check_backup_import(token, "")
    backup = checked["backup"]
    assert checked["native"] is True and checked["model"] is None and checked["other"] is None and not checked["known"]
    assert backup["kind"] == "native" and backup["reason"] == "uploaded" and backup["fw"] == "1.7.5"
    assert backup["at"] == 1_790_000_000 and backup["imported"] is True and backup["kept"] is True
    entry = mgr.confirm_backup_import(token, "alice")
    stored = mgr.backups.of("AABBCC00000A")[0]
    assert stored["id"] == entry["id"] and stored["reason"] == "uploaded" and stored["imported"] and stored["kept"]
    assert stored["digest"] == backup_store.native_digest(archive) and stored["model"] == dev["model"]
    _meta, data = mgr.backups.load(stored["id"])
    assert backup_store.native_archive(data) == archive
    again = await mgr.check_backup_import(await stage_zip(mgr, archive), "")
    assert again["known"] is True and again["model"] is None
    with pytest.raises(ShellyError, match="not been checked"):
        mgr.confirm_backup_import(await stage_zip(mgr, archive), "alice")


async def test_import_of_a_device_zip_without_a_time_is_known_by_its_content(net, shellys):
    """Without created_at every import gets its own time: the same file is still known
    (same device and content)."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    fields = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    archive = native_zip(manifest=fields)
    token = await stage_zip(mgr, archive)
    await mgr.check_backup_import(token, "")
    mgr.confirm_backup_import(token, "alice")
    mgr.backups.entries[0]["at"] -= 3600  # imported an hour ago
    again = await mgr.check_backup_import(await stage_zip(mgr, archive), "")
    assert again["known"] is True and again["model"] is None


async def test_staging_tells_a_backup_file_of_this_app_from_a_device_zip(net, shellys):
    """A backup file of this app (whatever its name) is staged as such: native False."""
    mgr = await native_manager(net, shellys)
    backup = await mgr.backup_now(A, "alice")
    content, _name = mgr.use_backup_download((await mgr.prepare_backup_download(backup["id"], "alice"))["token"])
    staged = await mgr.stage_backup_import(A, chunks(content), len(content))
    assert staged["native"] is False


@pytest.mark.parametrize("created", [None, "1790000000", True, 0, -5, 10**12])
async def test_import_of_a_device_zip_without_a_usable_time_takes_the_import_time(net, shellys, created):
    """created_at missing, not a whole number or too far ahead: the time of the import."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    fields = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    if created is not None:
        fields["created_at"] = created
    before = int(time.time())
    checked = await mgr.check_backup_import(await stage_zip(mgr, native_zip(manifest=fields)), "")
    assert before <= checked["backup"]["at"] <= int(time.time()) and checked["model"] is None


async def test_import_of_a_device_zip_of_another_model_or_unknown_model_is_refused(net, shellys):
    """Another model or app in the manifest, or one missing: a check line, nothing can be imported."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    own = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    for fields, unknown in (
        ({**own, "model": "SNSW-102P16EU", "app_name": "Plus1PM"}, False),
        ({**own, "app_name": "Plus1PM"}, False),
        ({k: v for k, v in own.items() if k != "model"}, True),
        ({**own, "app_name": 7}, True),
    ):
        token = await stage_zip(mgr, native_zip(manifest=fields))
        checked = await mgr.check_backup_import(token, "")
        model = checked["model"]
        assert model is not None and model["unknown"] is unknown and checked["known"] is False
        assert model["device_model"] == dev["model"] and model["device_type"] == dev["type"]
        with pytest.raises(ShellyError, match="not been checked"):
            mgr.confirm_backup_import(token, "alice")
    assert mgr.backups.of("AABBCC00000A") == []


async def test_import_of_a_device_zip_that_is_not_encrypted_too_large_or_no_backup(net, shellys, caplog):
    """Not encrypted, without manifest or no ZIP at all: refused (NATIVE_PLAIN, entry names only
    in the log); larger than NATIVE_MAX: refused at the upload already."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    own = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"]}
    for archive in (native_zip(encrypted=False, manifest={**own, "encrypt": False}), native_zip(manifest=False),
                    native_zip(plain=("data/fs.bin",), manifest={**own, "encrypt": True}), b"PK\x03\x04" + bytes(100)):  # fmt: skip
        token = await stage_zip(mgr, archive)
        with pytest.raises(ShellyError, match="not encrypted"):
            await mgr.check_backup_import(token, "")
    assert "import" in caplog.records[-1].getMessage() and "\x07" not in caplog.text
    large = b"PK\x03\x04" + bytes(shelly_backup.NATIVE_MAX)
    with pytest.raises(ValueError, match="too large"):
        await mgr.stage_backup_import(A, chunks(large), len(large))
    assert mgr.backups.of("AABBCC00000A") == []


async def test_import_of_a_device_zip_for_a_device_without_known_identity(net, shellys):
    """A device whose MAC address or generation is not known (never checked): model unknown."""
    mgr = await native_manager(net, shellys)
    dev = mgr.devices[A]
    archive = native_zip(manifest={**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"],
                                   "encrypt": True})  # fmt: skip
    dev.pop("mac", None)
    checked = await mgr.check_backup_import(await stage_zip(mgr, archive), "")
    assert checked["model"]["unknown"] is True


async def test_restore_of_an_uploaded_device_zip_never_counts_as_the_same_device(net, shellys):
    """An imported device ZIP is restored to its device as "Another device of the same model":
    preview and result say same_device False, the key is asked for (none stored)."""
    mgr = await native_manager(net, shellys)
    dev, device = mgr.devices[A], fake(shellys, net, A)
    archive = native_zip(manifest={**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"],
                                   "encrypt": True, "created_at": 1_790_000_000})  # fmt: skip
    token = await stage_zip(mgr, archive)
    await mgr.check_backup_import(token, "")
    entry = mgr.confirm_backup_import(token, "alice")
    preview = await mgr.preview_restore(entry["id"])
    assert preview["device"]["id"] == A and preview["same_device"] is False and preview["key_stored"] is False
    assert preview["targets"][0] == {"id": A, "name": "Kitchen", "own": True}
    mgr.reserve_restore(entry["id"], None, None, "alice", key=NATIVE_KEY, erase_acknowledged=True)
    await mgr.run_restore()
    job = mgr.restore_job
    assert job["error"] is None and job["result"]["same_device"] is False and job["result"]["confirmed"] is True
    assert bytes(device.upload) == archive and device.restored == [NATIVE_KEY]
    assert mgr.events.entries[-1]["other_device"] is True


async def test_import_of_a_device_zip_stores_the_key_entered_while_keys_are_stored(net, shellys):
    """While keys are stored, the key entered at the import is stored with the backup (the
    restore uses it); an invalid one is refused and leaves the file staged; without the
    option, or with an empty field, no key is stored."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    dev = mgr.devices[A]
    fields = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    token = await stage_zip(mgr, native_zip(manifest={**fields, "created_at": 1_790_000_000}))
    await mgr.check_backup_import(token, "")
    with pytest.raises(ValueError, match="Enter the key"):
        mgr.confirm_backup_import(token, "alice", "bad\nkey")
    entry = mgr.confirm_backup_import(token, "alice", f"  {NATIVE_KEY} ")
    assert entry["key"] is True and mgr.backup_keys.get(entry["id"]) == NATIVE_KEY
    preview = await mgr.preview_restore(entry["id"])
    assert preview["key_stored"] is True and preview["same_device"] is False
    token = await stage_zip(mgr, native_zip(manifest={**fields, "created_at": 1_790_000_100}, files=("data/other.bin",)))
    await mgr.check_backup_import(token, "")
    assert mgr.confirm_backup_import(token, "alice", "  ")["key"] is False
    await mgr.save_options({"backup_keys_store": False}, "alice")
    token = await stage_zip(mgr, native_zip(manifest={**fields, "created_at": 1_790_000_200}, files=("data/third.bin",)))
    await mgr.check_backup_import(token, "")
    assert mgr.confirm_backup_import(token, "alice", NATIVE_KEY)["key"] is False
    assert NATIVE_KEY.encode() not in written_files()


async def test_import_of_a_device_zip_whose_key_cannot_be_stored_keeps_nothing(net, shellys, monkeypatch, caplog):
    """A key that cannot be stored: the imported backup is removed again (KEY_NOT_STORED),
    no key and no event "imported" remain; a key that is no text is refused (400)."""
    mgr = await native_manager(net, shellys, backup_keys_store=True)
    dev = mgr.devices[A]
    fields = {**fake_shelly.NATIVE_MANIFEST, "model": dev["model"], "app_name": dev["type"], "encrypt": True}
    token = await stage_zip(mgr, native_zip(manifest=fields))
    await mgr.check_backup_import(token, "")
    with pytest.raises(ValueError, match="Enter the key"):
        mgr.confirm_backup_import(token, "alice", 1234)

    def fail(_backup_id, _key):
        raise ShellyError("disk full")

    monkeypatch.setattr(mgr.backup_keys, "store", fail)
    with pytest.raises(ShellyError, match="could not be stored"):
        mgr.confirm_backup_import(token, "alice", NATIVE_KEY)
    assert mgr.backups.of("AABBCC00000A") == [] and not backup_events_of(mgr, "imported")
    assert NATIVE_KEY not in caplog.text


def backup_events_of(mgr, event):
    """The backup events of the activity log with this event."""
    return [e for e in mgr.events.entries if e.get("event") == event]
