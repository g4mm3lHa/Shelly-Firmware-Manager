"""Firmware store: no automatic deletion, manual delete, downgrade of Gen2+ devices,
manual upload (stage + confirm).

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import datetime
import hashlib
import json
import time

import data_paths
import manager
import manager_core
import manager_store
import manager_transfer
import pytest
import shelly
import shelly_cloud
from conftest import OPTIONS, A, B, C
from helpers import chunks, firmware_zip, stage_upload, store
from shelly import ShellyError


async def test_no_automatic_deletion_of_stored_firmware(mgr, net):
    """Any number of versions stays stored after checks and installations."""
    await mgr.scan()
    for version in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.3.1", "1.4.0"):
        store(mgr, "Plus1", version)
    store(mgr, "SHSW-1", "1.13.0", gen=1)
    before = set(mgr.firmware)
    assert len(before) == 8
    mgr.cleanup_firmware()
    await mgr.scan()
    await mgr.check_device(A)
    assert set(mgr.firmware) == before
    assert all((data_paths.FW_DIR / n).is_file() for n in before)
    assert not hasattr(manager_store, "KEEP_PER_TYPE")


async def test_housekeeping_keeps_temporary_files_and_drops_orphans(mgr, net):
    """Entries without file are dropped; unknown files are kept and listed, temporary
    files too (they belong to a running download/upload); leftovers are removed at start."""
    name, _ = store(mgr, "Plus1", "1.3.0")
    gone, _ = store(mgr, "Plus1", "1.2.0")
    (data_paths.FW_DIR / gone).unlink()
    (data_paths.FW_DIR / ("f" * 64 + ".zip")).write_bytes(b"x" * 2000)  # not in the store
    part = data_paths.FW_DIR / (manager_transfer.UPLOAD_PREFIX + "abc")
    part.write_bytes(b"x")
    mgr.cleanup_firmware()
    assert name in mgr.firmware and gone not in mgr.firmware
    assert (data_paths.FW_DIR / ("f" * 64 + ".zip")).exists() and ("f" * 64 + ".zip") in mgr.unknown_files
    assert part.exists()
    manager.Manager(dict(OPTIONS), session=None, token="t")  # restart
    assert not part.exists()


async def test_total_size_and_sources_in_the_list(mgr, net):
    """Total store size; upload entries are marked and have no https flag."""
    store(mgr, "Plus1", "1.3.0")
    store(mgr, "Plus1", "1.2.0", source=manager_core.SOURCE_UPLOAD)
    assert mgr.store_size() == sum(m["size"] for m in mgr.firmware.values())
    by_version = {f["version"]: f for f in mgr.firmware_list()}
    assert by_version["1.3.0"]["source"] == "download" and by_version["1.3.0"]["https"] is True
    assert by_version["1.2.0"]["source"] == "upload" and by_version["1.2.0"]["https"] is None


async def test_free_space_of_the_store_volume(mgr, net, monkeypatch):
    """Free disk space for the Firmware tab; an unreadable volume gives None. The volume
    is stubbed: the real free space of the test host does not decide the result."""
    monkeypatch.setattr(type(mgr), "_free_space", lambda _self: 123_456_789)
    assert mgr.free_space() == 123_456_789

    def unreadable(_self):
        raise OSError("no volume")
    monkeypatch.setattr(type(mgr), "_free_space", unreadable)
    assert mgr.free_space() is None


async def test_entries_before_rc7_count_as_downloads(mgr, net):
    name, _ = store(mgr, "Plus1", "1.3.0")
    del mgr.firmware[name]["source"]
    assert mgr.firmware_list()[0]["source"] == "download"


async def test_delete_locked_only_while_installing(mgr, net):
    await mgr.scan()
    provided = mgr.devices[A]["file"]
    mgr.devices[A]["status"] = manager_core.STATUS_INSTALLING
    entry = next(f for f in mgr.firmware_list() if f["name"] == provided)
    assert not entry["deletable"] and "installed" in entry["locked"]
    with pytest.raises(shelly.ShellyError):
        mgr.delete_firmware(provided, confirm=True, acknowledged=True)
    assert provided in mgr.firmware


async def test_deleting_a_provided_file_releases_its_devices(mgr, net):
    """A file only provided to devices can be deleted: they lose the provision (status
    "Available", markers gone), the log entry names them, the next check decides
    again."""
    await mgr.scan()
    provided = mgr.devices[A]["file"]
    mgr.devices[A].update(status=manager_core.STATUS_ERROR, install_failed=True, step_target="1.7.0")
    entry = next(f for f in mgr.firmware_list() if f["name"] == provided)
    assert entry["deletable"] and entry["locked"] is None and {d["name"] for d in entry["devices"]} == {"Kitchen", "Garage"}
    mgr.delete_firmware(provided, user="u", confirm=True, acknowledged=True)
    assert provided not in mgr.firmware and not (data_paths.FW_DIR / provided).exists()
    for dev in (mgr.devices[A], mgr.devices[C]):
        assert dev["status"] == manager_core.STATUS_AVAILABLE and dev["file"] is None and dev["sha256"] is None
        assert "install_failed" not in dev and "step_target" not in dev and not manager_core.holds_file(dev)
        assert "check the device again" in dev["message"]
    assert not mgr.approval_matches(A, entry["sha256"])
    logged = mgr.events.entries[-1]
    assert logged["kind"] == "delete" and logged["released"] == ["Garage", "Kitchen"]
    await mgr.check_device(A)  # the next check provides the offer again (downloaded)
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY and net.downloads == 2


async def test_delete_needs_second_confirmation(mgr, net):
    name, _ = store(mgr, "Plus1", "1.3.0")
    for confirm, ack in ((False, False), (True, False), (False, True)):
        with pytest.raises(ValueError):
            mgr.delete_firmware(name, user="u", confirm=confirm, acknowledged=ack)
    assert name in mgr.firmware
    mgr.delete_firmware(name, user="u", confirm=True, acknowledged=True)
    assert name not in mgr.firmware and not (data_paths.FW_DIR / name).exists()
    entry = mgr.events.entries[-1]
    assert entry["kind"] == "delete" and entry["source"] == "download" and entry["user"] == "u"


async def test_downgrade_lists_all_older_stable_versions(mgr, net):
    """All stored older stable versions of the firmware ID, newest first;
    neither the installed nor newer versions, no pre-releases, no other types."""
    await mgr.scan()  # B has 1.5.0 installed, 1.5.0 is stored
    for version in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.6.0", "1.4.1-beta1"):
        store(mgr, "Plus1", version)
    store(mgr, "Plus2PM", "1.2.0")
    store(mgr, "Plus1", "0.9.0", gen=1)  # wrong generation
    versions = [v["version"] for v in mgr.downgrade_versions(B)]
    assert versions == ["1.4.0", "1.3.0", "1.2.0", "1.1.0", "1.0.0"]


async def test_downgrade_prefers_download_over_upload_of_the_same_version(mgr, net):
    await mgr.scan()
    store(mgr, "Plus1", "1.3.0", source=manager_core.SOURCE_UPLOAD, content=b"u" * 3000)
    name, _ = store(mgr, "Plus1", "1.3.0", content=b"d" * 3000)
    entries = mgr.downgrade_versions(B)
    assert [(e["version"], e["name"], e["source"]) for e in entries] == [("1.3.0", name, "download")]


async def test_downgrade_also_for_up_to_date_and_ignored_devices(mgr, net):
    """Up-to-date and ignored devices can be downgraded."""
    await mgr.scan()
    store(mgr, "Plus1", "1.4.0")
    mgr.set_ignored(B, True)
    assert mgr.devices[B]["status"] == manager_core.STATUS_CURRENT
    assert mgr.downgrade_versions(B) and mgr.downgrade_blocker(B) is None


async def test_no_downgrade_for_gen1(mgr, net):
    """Gen1 never offers a downgrade."""
    await mgr.scan()
    store(mgr, "SHSW-1", "1.13.0", gen=1)
    mgr.devices[A].update(gen=1, type="SHSW-1", version="20230913-112003/v1.14.0-gcb84623")
    assert mgr.downgrade_versions(A) == []
    assert "Gen1" in mgr.downgrade_blocker(A)


async def test_downgrade_refused_while_the_option_is_off(mgr, net, quick_install):
    """allow_downgrade off (missing option = off): blocked with the Settings hint and
    refused by install itself; the list of stored versions stays readable."""
    await mgr.scan()
    _name, sha = store(mgr, "Plus1", "1.4.0")
    mgr.allow_downgrade = False
    assert mgr.downgrade_blocker(B) == manager_store.DOWNGRADE_OFF
    assert [v["version"] for v in mgr.downgrade_versions(B)] == ["1.4.0"]
    assert await mgr.install(B, sha, approved_by="u", downgrade=True) is False
    assert mgr.devices[B]["version"] == "1.5.0"
    off = manager.Manager({k: v for k, v in OPTIONS.items() if k != "allow_downgrade"}, session=None, token="t")
    assert off.allow_downgrade is False and off.public_state()["allow_downgrade"] is False


async def test_downgrade_blocked_during_check_and_without_download_url(mgr, net):
    await mgr.scan()
    store(mgr, "Plus1", "1.4.0")
    mgr.reserve_check("all")
    assert "Check" in mgr.downgrade_blocker(B)
    mgr.progress = None
    mgr.download_base = None
    assert "download base URL" in mgr.downgrade_blocker(B)


async def test_downgrade_installs_the_selected_version(mgr, net, monkeypatch, quick_install):
    """End to end: same install path, target = stored older version; the device's
    newer offer is shown as available again; logged as downgrade."""
    await mgr.scan()  # A: 1.4.0 with 1.5.0 provided (ready)
    name, sha = store(mgr, "Plus1", "1.3.0")
    served = []

    async def trigger(_session, _gen, origin, url, _auth=None):
        assert url.endswith("/" + name)
        served.append(mgr.may_download(name, "192.168.1.10"))  # Shelly fetches the file
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.3.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    assert await mgr.install(A, sha, "alice", downgrade=True) is True
    dev = mgr.devices[A]
    assert served == [True] and dev["version"] == "1.3.0"
    assert dev["status"] == manager_core.STATUS_AVAILABLE and "a newer version is provided again" in dev["message"]
    assert "downgrade" not in dev and mgr.notified[-1][0] == "Shelly downgraded: Kitchen"
    events = [e for e in mgr.events.entries if e["kind"] == "install"]
    assert [e["event"] for e in events] == ["started", "confirmed"]
    assert all(e["downgrade"] and e["old"] == "1.4.0" and e["new"] == "1.3.0" for e in events)
    assert name in mgr.firmware  # nothing deleted afterwards
    await mgr.check_device(A)  # the newer version is provided again from the store
    assert mgr.devices[A]["status"] == manager_core.STATUS_READY and net.downloads == 1


async def test_running_downgrade_keeps_the_section_and_names_its_target(mgr, net, monkeypatch, quick_install):
    """While a downgrade runs the device is no offered update: it stays in the section it
    had before (up to date) and the state names the target version; afterwards both
    markers are gone."""
    await mgr.scan()  # B: 1.5.0, up to date
    _name, sha = store(mgr, "Plus1", "1.4.0")
    seen = []

    async def trigger(_session, _gen, origin, _url, _auth=None):
        view = next(d for d in mgr.public_state()["devices"] if d["id"] == B)
        seen.append((view["section"], view["status"], view["downgrade"], view["target"], view["offer_version"]))
        device = net.by_origin(origin)
        net.devices[device] = (*net.devices[device][:2], "1.4.0", "1.5.0")

    monkeypatch.setattr(shelly, "trigger_update", trigger)
    assert await mgr.install(B, sha, "alice", downgrade=True) is True
    assert seen == [(manager_core.SECTION_UP_TO_DATE, manager_core.STATUS_INSTALLING, True, "1.4.0", "1.5.0")]
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == B)
    assert view["target"] is None and "downgrade_from" not in mgr.devices[B]
    # a device with a provided update stays in "Updates available" while it downgrades
    dev = {"status": manager_core.STATUS_INSTALLING, "downgrade": True, "downgrade_from": manager_core.SECTION_UPDATES}
    assert manager_core.section_of(dev) == manager_core.SECTION_UPDATES


async def test_downgrade_refused_while_an_installation_is_scheduled(mgr, net, quick_install):
    """A scheduled installation blocks the downgrade of its device like "Install"."""
    await mgr.scan()  # A: 1.4.0 with 1.5.0 provided
    _name, sha = store(mgr, "Plus1", "1.3.0")
    at = datetime.datetime.fromtimestamp(time.time() + 7200, mgr.tz).strftime("%Y-%m-%dT%H:%M")
    mgr.plan_install(A, mgr.devices[A]["sha256"], at, "alice")
    assert mgr.downgrade_blocker(A) == manager_store.DOWNGRADE_PLANNED
    assert await mgr.install(A, sha, "u", downgrade=True) is False and mgr.devices[A]["version"] == "1.4.0"
    mgr.cancel_plan(A, "alice")
    assert mgr.downgrade_blocker(A) is None


async def test_downgrade_blocked_while_a_stored_version_is_offered_without_the_server(mgr, net, quick_install):
    """A stored version offered without the update server's answer (store fallback) blocks
    the downgrade of its device: code in the state, text of the refusal, install refused;
    once the server answers again the downgrade is possible."""
    store(mgr, "Plus1", "1.6.0")
    _name, older = store(mgr, "Plus1", "1.4.0")
    net.offer_error = ShellyError("408, 'Request Timeout'")
    await mgr.scan()  # B: 1.5.0, stored 1.6.0 offered for a manual installation
    assert mgr.devices[B]["store_fallback"] is True
    assert mgr.downgrade_block(B) == manager_core.BLOCK_DOWNGRADE_FALLBACK
    assert mgr.downgrade_blocker(B) == manager_store.DOWNGRADE_FALLBACK
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == B)["downgrade_blocker"] == "store_fallback"
    assert await mgr.install(B, older, "u", downgrade=True) is False and mgr.devices[B]["version"] == "1.5.0"
    net.offer_error = None
    await mgr.check_device(B)
    assert "store_fallback" not in mgr.devices[B] and mgr.downgrade_blocker(B) is None


async def test_failed_downgrade_leaves_no_file_to_install(mgr, net, monkeypatch, quick_install):
    """A downgrade discards a store fallback: after it failed the device shows the error and
    offers nothing – the older file is not offered for "Install"; the next check decides."""
    store(mgr, "Plus1", "1.6.0")
    _name, older = store(mgr, "Plus1", "1.3.0")
    net.offer_error = ShellyError("408, 'Request Timeout'")
    await mgr.scan()  # A: 1.4.0, stored 1.6.0 offered without the server's answer
    monkeypatch.setattr(mgr, "downgrade_blocker", lambda _device_id: None)  # past the block

    async def refuse(*_args):
        raise ShellyError("Update refused")

    monkeypatch.setattr(shelly, "trigger_update", refuse)
    assert await mgr.install(A, older, "alice", downgrade=True) is False
    dev = mgr.devices[A]
    assert dev["status"] == manager_core.STATUS_ERROR and "store_fallback" not in dev and "install_failed" not in dev
    assert not manager_core.holds_file(dev) and not mgr.approval_matches(A, older)
    view = next(d for d in mgr.public_state()["devices"] if d["id"] == A)
    assert view["install_blocker"] == manager_core.BLOCK_NOT_PROVIDED and view["retry"] is False
    assert view["section"] == manager_core.SECTION_ATTENTION


async def test_downgrade_refused_for_unknown_or_newer_file(mgr, net):
    await mgr.scan()
    _, newer = store(mgr, "Plus1", "1.6.0")
    assert await mgr.install(B, "0" * 64, "u", downgrade=True) is False
    assert await mgr.install(B, newer, "u", downgrade=True) is False
    assert mgr.installing == set() and mgr.devices[B]["status"] == manager_core.STATUS_CURRENT


async def test_failed_downgrade_is_an_error_and_keeps_the_files(mgr, net, monkeypatch, quick_install):
    await mgr.scan()
    name, sha = store(mgr, "Plus1", "1.3.0")

    async def refuse(*_args, **_kwargs):
        raise shelly.ShellyError("Shelly refused the update")

    monkeypatch.setattr(shelly, "trigger_update", refuse)
    assert await mgr.install(B, sha, "u", downgrade=True) is False
    dev = mgr.devices[B]
    assert dev["status"] == manager_core.STATUS_ERROR and "refused" in dev["message"]
    assert "downgrade" not in dev and name in mgr.firmware
    assert mgr.events.entries[-1]["event"] == "failed" and mgr.events.entries[-1]["downgrade"]


async def test_restart_during_downgrade_is_unconfirmed(mgr, net):
    await mgr.scan()
    mgr.devices[B].update(status=manager_core.STATUS_INSTALLING, downgrade=True)
    mgr.save()
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[B]["status"] == manager_core.STATUS_UNCLEAR and "downgrade" not in m.devices[B]


async def test_upload_prefills_from_manifest_and_registers(mgr, net):
    """Type/version pre-filled from manifest.json, confirmed by the user; a
    matching SHA-256 is recorded as checked."""
    await mgr.scan()
    data = firmware_zip({"name": "Plus1", "platform": "esp32", "build_id": "20240101-000000/1.3.0-gabc"})
    staged = await stage_upload(mgr, chunks(data), "plus1-1.3.0.zip", len(data), "alice")
    assert staged["detected"] == {"type": "Plus1", "version": "1.3.0"} and staged["types"] == ["Plus1"]
    sha = hashlib.sha256(data).hexdigest()
    assert staged["sha256"] == sha and staged["size"] == len(data)
    entry = mgr.confirm_upload(staged["token"], "Plus1", "1.3.0", sha.upper(), "alice")
    assert entry["source"] == "upload" and entry["sha_checked"] is True and entry["gen"] == 2
    assert (data_paths.FW_DIR / entry["name"]).read_bytes() == data
    assert [v["version"] for v in mgr.downgrade_versions(B)] == ["1.3.0"]
    log = mgr.events.entries[-1]
    assert log["kind"] == "upload" and log["user"] == "alice" and log["sha_checked"] is True
    assert not list(data_paths.FW_DIR.glob(manager_transfer.UPLOAD_PREFIX + "*"))


async def test_upload_without_manifest_or_sha(mgr, net):
    await mgr.scan()
    data = firmware_zip()
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data))
    assert staged["detected"] == {"type": None, "version": None}
    entry = mgr.confirm_upload(staged["token"], "Plus1", "1.2.0", "")
    assert entry["sha_checked"] is False


async def test_upload_sha_mismatch_keeps_the_upload_for_a_correction(mgr, net):
    await mgr.scan()
    data = firmware_zip()
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data))
    with pytest.raises(shelly.ShellyError, match="does not match"):
        mgr.confirm_upload(staged["token"], "Plus1", "1.2.0", "a" * 64)
    with pytest.raises(ValueError):
        mgr.confirm_upload(staged["token"], "Plus1", "1.2.0", "xyz")
    mgr.confirm_upload(staged["token"], "Plus1", "1.2.0", hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize(
    ("fw_type", "version"),
    [("Plus2PM", "1.2.0"), ("SHSW-1", "1.2.0"), ("Plus1", "1.2.0-beta1"), ("Plus1", "1.2"), ("Plus1", None)],
)
async def test_upload_refuses_unknown_type_or_unstable_version(mgr, net, fw_type, version):
    await mgr.scan()
    data = firmware_zip()
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data))
    with pytest.raises(ValueError):
        mgr.confirm_upload(staged["token"], fw_type, version)
    assert mgr.firmware_list()[0]["source"] == "download"  # nothing registered


async def test_upload_refuses_duplicates(mgr, net):
    await mgr.scan()
    stored = next(iter(mgr.firmware))
    data = (data_paths.FW_DIR / stored).read_bytes()
    staged = await stage_upload(mgr, chunks(data), "same.bin", len(data))  # any extension
    assert staged["duplicate"] == "Plus1 1.5.0"
    with pytest.raises(shelly.ShellyError, match="already stored"):
        mgr.confirm_upload(staged["token"], "Plus1", "1.4.0")
    data2 = firmware_zip()
    staged = await stage_upload(mgr, chunks(data2), "other.zip", len(data2))
    with pytest.raises(shelly.ShellyError, match="already stored"):
        mgr.confirm_upload(staged["token"], "Plus1", "1.5.0")


async def test_upload_checks_extension_size_and_zip_format(mgr, net):
    with pytest.raises(ValueError, match="zip"):
        await stage_upload(mgr, chunks(b"x" * 5000), "fw.exe", 5000)
    with pytest.raises(ValueError, match="small"):
        await stage_upload(mgr, chunks(b"x" * 10), "fw.bin", 10)
    with pytest.raises(ValueError, match="64 MB"):
        await stage_upload(mgr, chunks(b""), "fw.bin", shelly_cloud.MAX_FW_SIZE + 1)
    with pytest.raises(ValueError, match="ZIP"):
        await stage_upload(mgr, chunks(b"x" * 5000), "fw.zip", 5000)
    with pytest.raises(ValueError, match="larger than announced"):
        await stage_upload(mgr, chunks(b"x" * 6000), "fw.bin", 5000)
    with pytest.raises(ValueError, match="incomplete"):
        await stage_upload(mgr, chunks(b"x" * 4000), "fw.bin", 5000)
    assert not list(data_paths.FW_DIR.glob(manager_core.PART_PREFIX + "*"))


async def test_upload_token_expiry_and_cancel(mgr, net, monkeypatch):
    await mgr.scan()
    data = firmware_zip()
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data))
    with pytest.raises(shelly.ShellyError):
        mgr.confirm_upload("0" * 32, "Plus1", "1.2.0")
    mgr.cancel_upload(staged["token"])
    assert mgr._upload.payload is None and not list(data_paths.FW_DIR.glob(manager_core.PART_PREFIX + "*"))
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data))
    mgr._upload._deadline -= manager_transfer.UPLOAD_TTL_S + 1
    with pytest.raises(shelly.ShellyError, match="upload the file again"):
        mgr.confirm_upload(staged["token"], "Plus1", "1.2.0")


async def test_uploaded_file_is_provided_as_update(mgr, net):
    """An uploaded file is provided when the server offers exactly its version (Gen2+:
    the server decides) – marked as upload, nothing is downloaded."""
    await mgr.scan()
    for name in list(mgr.firmware):
        (data_paths.FW_DIR / name).unlink()
    mgr.firmware.clear()
    upload, _ = store(mgr, "Plus1", "1.5.0", source=manager_core.SOURCE_UPLOAD, content=b"u" * 3000)
    downloads = net.downloads
    await mgr.check_device(A)
    assert net.downloads == downloads
    assert mgr.devices[A]["file"] == upload and mgr.devices[A]["offer_source"] == "upload"
    listed = next(f for f in mgr.firmware_list() if f["name"] == upload)
    assert listed["devices"] == [{"id": A, "name": "Kitchen"}] and listed["deletable"]


async def test_stored_changelog_is_available_for_the_firmware_tab(mgr, net):
    """The list flags a stored changelog; the text comes from the store
    entry only (one version, entries marked) – nothing is requested for it."""
    await mgr.scan()
    name = mgr.devices[A]["file"]
    other, _ = store(mgr, "Plus1", "1.3.0")
    mgr.firmware[name]["changelog"] = {"date": "2026-10-01", "entries": [
        {"category": "Security", "text": "Fix", "models": []}, {"category": None, "text": "For Plus 1", "models": ["ShellyPlus1"]}]}
    flags = {f["name"]: f["changelog"] for f in mgr.firmware_list()}
    assert flags == {name: True, other: False}
    [version] = mgr.firmware_changelog(name)
    assert (version["version"], version["date"]) == ("1.5.0", "2026-10-01")
    assert version["entries"][0]["security"] and version["entries"][1]["this_model"]
    assert mgr.firmware_changelog(other) is None


async def test_firmware_list_names_the_devices_with_their_ids(mgr, net):
    """The Firmware tab gets ID and name of every device a file is provided
    for (Install button), ordered by name; other files have none."""
    await mgr.scan()
    other, _ = store(mgr, "Plus1", "1.3.0")
    files = {f["name"]: f for f in mgr.firmware_list()}
    assert files[mgr.devices[A]["file"]]["devices"] == [{"id": C, "name": "Garage"}, {"id": A, "name": "Kitchen"}]
    assert files[other]["devices"] == [] and all("used_by" not in f for f in files.values())


async def test_deletion_refused_during_check(mgr, net):
    """Firmware cannot be deleted while a check is reserved or running."""
    await mgr.scan()
    name = next(iter(mgr.firmware))
    mgr.reserve_check("device", B)
    with pytest.raises(ShellyError):
        mgr.delete_firmware(name, user="u")
    assert all(not f["deletable"] for f in mgr.firmware_list())
    mgr.progress = None
    mgr.activity.clear()


# ---------------------------------------------------------------- Files read back from the disk


def put_file(data, name=None):
    """Write a file into the firmware folder under its SHA-256 name (or the given one)."""
    sha = hashlib.sha256(data).hexdigest()
    name = name or f"{sha}.zip"
    (data_paths.FW_DIR / name).write_bytes(data)
    return name, sha


async def test_files_on_disk_are_read_back_at_start(net):
    """Unlisted files are taken over when their content proves firmware ID and version
    (manifest of a Gen2+ archive, or a device that holds exactly this file); all other
    files stay as unknown files. One warning names them, a restart reports nothing new."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    by_manifest, sha = put_file(firmware_zip({"name": "Plus1", "version": "1.6.0"}))
    no_manifest, _ = put_file(firmware_zip(None, size=6000))
    beta, _ = put_file(firmware_zip({"name": "Plus1", "version": "1.7.0-beta1"}))
    held, held_sha = put_file(b"g1" * 3000)
    data = firmware_zip({"name": "Plus1", "version": "1.5.5"})
    download, _ = put_file(data, hashlib.sha256(data).hexdigest() + ".bin")  # as a Gen2+ download is stored
    no_archive, _ = put_file(b"bin" * 2000, hashlib.sha256(b"bin" * 2000).hexdigest() + ".bin")
    renamed = "a" * 64 + ".zip"
    put_file(firmware_zip({"name": "Plus1", "version": "1.8.0"}), renamed)  # content does not match the name
    m.devices[A] = {"name": "Kitchen", "gen": 1, "type": "SHSW-1", "file": held, "sha256": held_sha,
                    "pending_version": "v1.14.0", "status": manager_core.STATUS_READY}
    await m.adopt_files()
    assert m.firmware[by_manifest]["type"] == "Plus1" and m.firmware[by_manifest]["version"] == "1.6.0"
    assert m.firmware[by_manifest]["adopted"] is True and m.firmware[by_manifest]["https"] is None
    assert (m.firmware[download]["version"], m.firmware[download]["gen"]) == ("1.5.5", 2)
    assert m.firmware[download]["adopted"] is True and m.firmware[download]["source"] == manager_core.SOURCE_DOWNLOAD
    # A Gen1 file counts as imported: the device loses it until its next check
    assert m.firmware[held]["type"] == "SHSW-1" and m.firmware[held]["gen"] == 1
    assert m.firmware[held]["source"] == manager_core.SOURCE_IMPORT and m.firmware[held]["https"] is None
    assert m.devices[A]["status"] == manager_core.STATUS_AVAILABLE and m.devices[A]["file"] is None
    assert m.devices[A]["message"] == manager_store.GEN1_MARKED_MESSAGE and not m.approval_matches(A, held_sha)
    assert await m._stored_firmware("SHSW-1", "v1.14.0", 1) is None  # never instead of a download
    assert set(m.unknown_files) == {no_manifest, beta, renamed, no_archive}
    entry = m.events.entries[-1]
    assert entry["kind"] == "store" and entry["severity"] == "warning" and entry["unknown"] == 4
    assert {a["version"] for a in entry["adopted"]} == {"1.6.0", "1.5.5", "v1.14.0"}
    listed = {f["name"]: f for f in m.firmware_list()}
    assert listed[by_manifest]["adopted"] is True and listed[renamed]["unknown"] is True
    restarted = manager.Manager(dict(OPTIONS), session=None, token="t")
    count = len(restarted.events.entries)
    await restarted.adopt_files()
    assert len(restarted.events.entries) == count and set(restarted.unknown_files) == set(m.unknown_files)
    assert all((data_paths.FW_DIR / n).exists() for n in (no_manifest, beta, renamed))


def test_source_of_a_store_entry():
    """A missing label is a download (entries of old states), an unknown one an import."""
    source = manager.Manager._source
    assert source({}) == source({"source": "download"}) == manager_core.SOURCE_DOWNLOAD
    assert source({"source": "upload"}) == manager_core.SOURCE_UPLOAD
    assert source({"source": "import"}) == source({"source": "mirror"}) == source({"source": None}) == "import"


async def test_file_read_back_is_used_only_for_a_matching_offer(net):
    """A Gen2+ file read back from the disk is provided only for an offer whose URL names
    its SHA-256 (then it counts as verified), never as store fallback or downgrade."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    name, sha = put_file(firmware_zip({"name": "Plus1", "version": "1.3.0"}))
    await m.adopt_files()
    m.devices[A] = {"name": "Kitchen", "gen": 2, "type": "Plus1", "version": "1.4.0"}
    assert m.downgrade_versions(A) == [] and m._downgrade_candidates(m._stored_versions()) == {}
    assert await m._store_offer({"type": "Plus1", "gen": 2, "version": "1.2.0"}) is None
    assert await m._stored_firmware("Plus1", "1.3.0", 2) is None
    assert await m._stored_firmware("Plus1", "1.3.0", 2, offered_sha="b" * 64) is None
    found = await m._stored_firmware("Plus1", "1.3.0", 2, offered_sha=sha)
    assert found and found[0] == name and "adopted" not in m.firmware[name] and m.firmware[name]["https"] is True
    assert [v["version"] for v in m.downgrade_versions(A)] == ["1.3.0"]


async def test_unknown_file_is_deleted_only_on_request(mgr, net):
    """An unknown file stays until the user deletes it (second confirmation, not during
    the full check); the log names its SHA-256."""
    name, sha = put_file(b"unknown" * 500)
    mgr.cleanup_firmware()
    assert name in mgr.unknown_files
    with pytest.raises(ValueError):
        mgr.delete_firmware(name, confirm=True)
    mgr.reserve_check("all")
    with pytest.raises(ShellyError):
        mgr.delete_firmware(name, confirm=True, acknowledged=True)
    mgr._end_check()
    mgr.delete_firmware(name, user="u", confirm=True, acknowledged=True)
    assert not (data_paths.FW_DIR / name).exists() and name not in mgr.unknown_files
    entry = mgr.events.entries[-1]
    assert entry["kind"] == "delete" and entry["unknown"] is True and entry["sha256"] == sha


@pytest.mark.parametrize("marker", ["install_failed", "store_fallback"])
async def test_gen1_marking_also_takes_the_file_of_a_failed_installation(net, marker):
    """A Gen1 device that still holds its file after a failed installation (retry
    possible) or as store fallback loses it too: no retry with a now imported file."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    gen1, sha = store(m, "SHSW-1", "20230913-112003/v1.14.0-gcb84623", gen=1)
    m.devices[A] = {"name": "Hall", "status": manager_core.STATUS_ERROR, marker: True, "file": gen1, "sha256": sha}
    m.save()
    state = json.loads(data_paths.STATE_FILE.read_text())
    state.pop("gen1_imports_marked")  # as written by 3.8.0
    data_paths.STATE_FILE.write_text(json.dumps(state))
    old = manager.Manager(dict(OPTIONS), session=None, token="t")
    await old.adopt_files()
    dev = old.devices[A]
    assert dev["status"] == manager_core.STATUS_AVAILABLE and dev["file"] is None and marker not in dev
    assert not old.approval_matches(A, sha)


async def test_gen1_entries_of_an_older_state_are_marked_imported_once(net):
    """A state of 3.8.0 or older (no marker): every Gen1 store entry becomes an imported
    file once – those versions stored imports as downloads; a device it was provided
    for loses the provision. Gen2+ entries stay; later Gen1 downloads stay downloads."""
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    gen1, gen1_sha = store(m, "SHSW-1", "20230913-112003/v1.14.0-gcb84623", gen=1)
    gen2, _ = store(m, "Plus1", "1.5.0")
    m.devices[A] = {"name": "Hall", "status": manager_core.STATUS_READY, "file": gen1, "sha256": gen1_sha}
    m.save()
    state = json.loads(data_paths.STATE_FILE.read_text())
    state.pop("gen1_imports_marked")  # as written by 3.8.0
    data_paths.STATE_FILE.write_text(json.dumps(state))
    old = manager.Manager(dict(OPTIONS), session=None, token="t")
    await old.adopt_files()
    assert old.firmware[gen1]["source"] == manager_core.SOURCE_IMPORT and old.firmware[gen1]["https"] is None
    assert old.firmware[gen2]["source"] == manager_core.SOURCE_DOWNLOAD
    assert old.devices[A]["status"] == manager_core.STATUS_AVAILABLE and old.devices[A]["file"] is None
    assert json.loads(data_paths.STATE_FILE.read_text())["gen1_imports_marked"] is True
    later, _ = store(old, "SHSW-25", "20230913-112003/v1.14.0-gcb84623", gen=1)
    old.save()
    again = manager.Manager(dict(OPTIONS), session=None, token="t")
    await again.adopt_files()
    assert again.firmware[later]["source"] == manager_core.SOURCE_DOWNLOAD  # marked only once


async def test_installed_versions_are_marked_and_counted(mgr, net):
    """Firmware tab: a stored Gen2+ version that listed devices run is marked with their
    names; Settings: stored installed versions and those the next check downloads."""
    await mgr.scan()  # Kitchen and Garage run 1.4.0, Hall 1.5.0 (up to date); 1.5.0 is downloaded
    name, _ = store(mgr, "Plus1", "1.4.0")
    listed = {f["version"]: f for f in mgr.firmware_list()}
    assert listed["1.4.0"]["installed"] == ["Garage", "Kitchen"] and listed["1.5.0"]["installed"] == ["Hall"]
    usage = mgr.installed_versions()
    assert (usage["stored"], usage["pending"]) == (2, 0)
    assert usage["stored_size"] == listed["1.4.0"]["size"] + listed["1.5.0"]["size"]
    (data_paths.FW_DIR / name).unlink()
    usage = mgr.installed_versions()
    assert (usage["stored"], usage["pending"]) == (1, 0)  # 1.4.0 is no longer offered: not counted
    del mgr.firmware[[n for n, m in mgr.firmware.items() if m["version"] == "1.5.0"][0]]
    usage = mgr.installed_versions()
    assert (usage["stored"], usage["pending"], usage["pending_size"]) == (0, 1, None)
    ways = {d["name"]: d["way_back"] for d in mgr.public_state()["devices"]}
    assert ways["Hall"] == {"version": "1.5.0", "stored": False}
