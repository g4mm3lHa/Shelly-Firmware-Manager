"""Persistence: state.json, activity log (JSON Lines), credentials, UI table settings.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import json
import os
from datetime import UTC, datetime

import app_options
import backup_store
import changelog
import data_paths
import device_tls
import events
import manager
import manager_core
import pytest
import timetable
from backup_store import BackupStore
from conftest import OPTIONS, A, B, C
from credentials import BackupKeys, Credentials
from events import EventLog
from helpers import chunks, firmware_zip, stage_upload


async def test_partial_downloads_removed_at_start(net):
    """Leftover .part files from a crash are deleted when the app starts."""
    fw = data_paths.FW_DIR
    fw.mkdir(parents=True)
    (fw / ".part-0123456789abcdef").write_bytes(b"half")
    (fw / ("a" * 64 + ".zip")).write_bytes(b"keep")
    manager.Manager(dict(OPTIONS), session=None, token="t")
    assert not (fw / ".part-0123456789abcdef").exists()
    assert (fw / ("a" * 64 + ".zip")).exists()


async def test_save_failure_keeps_previous_state(mgr, net, monkeypatch):
    """Write error (e.g. disk full): old state.json intact, error shown, check continues."""
    await mgr.scan()
    old = data_paths.STATE_FILE.read_text()
    backup = data_paths.STATE_FILE.with_suffix(".bak").read_text()
    real = os.fsync

    def failing(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", failing)
    assert await mgr.scan() is True
    assert data_paths.STATE_FILE.read_text() == old
    assert data_paths.STATE_FILE.with_suffix(".bak").read_text() == backup
    assert "No space left" in mgr.storage_error
    assert mgr.public_state()["storage_error"]
    assert not data_paths.STATE_FILE.with_suffix(".tmp").exists()
    monkeypatch.setattr(os, "fsync", real)
    assert mgr.save() and mgr.storage_error is None


async def test_start_id_new_with_every_start(net):
    """The state carries a random mark of the app start (Settings tab: reload once the
    restarted app answers with a new one); it is not stored."""
    first = manager.Manager(dict(OPTIONS), session=None, token="t")
    second = manager.Manager(dict(OPTIONS), session=None, token="t")
    mark = first.public_state()["start_id"]
    assert len(mark) == 16 and mark != second.public_state()["start_id"]
    first.save()
    assert mark not in data_paths.STATE_FILE.read_text()


async def test_state_file_compact_and_no_runtime_state(mgr, net):
    """state.json is compact JSON and does not persist activity/progress."""
    await mgr.scan()
    text = data_paths.STATE_FILE.read_text()
    assert "\n" not in text and "activity" not in text and "progress" not in json.loads(text)


async def test_restart_during_install_is_unconfirmed(net):
    """An installation interrupted by a restart is never shown as success."""
    data_paths.STATE_FILE.write_text(json.dumps({"devices": {A: {"name": "K", "status": "installing", "last_check": 5}}}))
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["status"] == manager_core.STATUS_UNCLEAR
    assert m.progress is None and m.activity == {}


def test_no_shared_password_fallback(tmp_path):
    """Credentials only come from per-device entries."""
    creds = Credentials(tmp_path / "c.json")
    assert creds.auth_for(A, 2) is None and creds.auth_for(A, 1) is None


def test_password_length_per_generation():
    """A Gen1 Shelly takes at most 50 characters, Gen2+ up to 128."""
    assert Credentials.candidate(1, None, "x" * 50).password == "x" * 50
    with pytest.raises(ValueError, match="1–50 characters"):
        Credentials.candidate(1, None, "x" * 51)
    assert Credentials.candidate(2, "shellyplus1-aa", "x" * 128).realm == "shellyplus1-aa"
    with pytest.raises(ValueError, match="1–128 characters"):
        Credentials.candidate(2, "shellyplus1-aa", "x" * 129)


def test_gen1_user_name_is_stored_only_when_not_admin(tmp_path):
    """A Gen1 entry carries "user" only for another name than "admin"; an entry without
    it (also of older versions) signs in as "admin"; Gen2+ entries have no user name."""
    path = tmp_path / "c.json"
    creds = Credentials(path)
    creds.store(A, Credentials.candidate(1, None, "pw-a"))
    creds.store(B, Credentials.candidate(1, None, "pw-b", "ops-1"))
    creds.store(C, Credentials.candidate(2, "shellyplus1-aa", "pw-c", "admin"))
    saved = json.loads(path.read_text())
    assert saved[A] == {"gen": 1, "password": "pw-a"} and saved[B] == {"gen": 1, "password": "pw-b", "user": "ops-1"}
    assert "user" not in saved[C]
    again = Credentials(path)
    assert again.auth_for(A, 1).user == "admin" and again.username_for(A) == "admin"
    assert again.auth_for(B, 1).user == "ops-1" and again.username_for(B) == "ops-1"
    assert again.auth_for(C, 2).user == "admin" and again.username_for("unknown") == "admin"


@pytest.mark.parametrize("name", ["", "a:b", "a b", "Bürger", "x" * 51, "tab\t", 7])
def test_gen1_user_name_is_validated(name):
    """1–50 printable ASCII characters without space or colon (Basic Auth splits at the
    first colon); the refusal has its own text, not the one of the password."""
    with pytest.raises(ValueError, match="user name must have 1–50 characters"):
        Credentials.candidate(1, None, "pw", name)
    assert Credentials.candidate(1, None, "pw", "x" * 50).user == "x" * 50
    assert Credentials.candidate(1, None, "pw", "Ops_1!~").user == "Ops_1!~"


def test_gen2_user_name_is_always_admin():
    """A Gen2+ candidate refuses another user name than "admin"."""
    with pytest.raises(ValueError, match="always use the user name"):
        Credentials.candidate(2, "shellyplus1-aa", "pw", "ops")
    assert Credentials.candidate(2, "shellyplus1-aa", "pw", "admin").user == "admin"


def test_log_limit_trims_once_and_keeps_limit(tmp_path):
    """Initial trim to the newest 1000; a configured 3000 survives a restart."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    path.write_text(json.dumps([{"ts": now - 5000 + i, "kind": "check", "ok": True, "n": i} for i in range(5000)]))
    log = EventLog(path, 90, 1000)
    assert len(log.entries) == 1000 and log.entries[-1]["n"] == 4999
    path.write_text(json.dumps([{"ts": now - 5000 + i, "kind": "check", "ok": True} for i in range(5000)]))
    assert len(EventLog(path, 90, 3000).entries) == 3000
    assert len(EventLog(path, 90, 3000).entries) == 3000


async def test_upload_log_entries_survive_a_restart(mgr, net):
    """The log kind "upload" is kept when the log is loaded again."""
    await mgr.scan()
    data = firmware_zip()
    staged = await stage_upload(mgr, chunks(data), "fw.zip", len(data), "alice")
    mgr.confirm_upload(staged["token"], "Plus1", "1.2.0", None, "alice")
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert any(e["kind"] == "upload" and e["version"] == "1.2.0" for e in m.events.entries)


# ---------------------------------------------------------------- Activity log storage


def without_id(entries):
    """Entries without the "id" every entry carries since 3.1.1."""
    return [{k: v for k, v in e.items() if k != "id"} for e in entries]


def test_log_array_of_3_0_0_is_converted_once(tmp_path):
    """The JSON array written by 3.0.0 is read and rewritten as JSON Lines; historic
    entries (also without severity) stay unchanged apart from the ID added by 3.1.1."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    old = [{"ts": now, "kind": "check", "ok": False, "result": "x"}, {"ts": now, "kind": "upload", "ok": True}]
    path.write_text(json.dumps(old))
    log = EventLog(path, 90, 1000)
    assert without_id(log.entries) == old
    assert without_id([json.loads(line) for line in path.read_text().splitlines()]) == old
    log.add("delete", type="t")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert without_id(lines[:2]) == old and lines[2]["severity"] == "success"
    assert EventLog(path, 90, 1000).entries == lines


def test_log_entries_get_an_id_once(tmp_path, monkeypatch):
    """Entries of older versions get an ID at the first start (one rewrite);
    afterwards the file is left alone and new entries carry their own ID."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    path.write_text("".join(json.dumps({"ts": now, "kind": "check", "ok": True, "n": n}) + "\n" for n in range(3)))
    log = EventLog(path, 90, 1000)
    ids = [e["id"] for e in log.entries]
    assert len(set(ids)) == 3 and all(events.ENTRY_ID_RE.match(i) for i in ids)
    stored = path.read_text()
    assert [json.loads(line)["id"] for line in stored.splitlines()] == ids
    monkeypatch.setattr(EventLog, "_compact", lambda _self: pytest.fail("rewritten again"))
    again = EventLog(path, 90, 1000)
    assert [e["id"] for e in again.entries] == ids and path.read_text() == stored
    assert events.ENTRY_ID_RE.match(again.add("check")["id"])


def test_log_entry_can_be_deleted_and_the_log_cleared(tmp_path):
    """A single entry is removed from memory and file; clearing removes all
    entries and leaves one entry that names the user."""
    path = tmp_path / "events.json"
    log = EventLog(path, 90, 1000)
    first, second, third = (log.add("check", n=n) for n in range(3))
    assert log.remove(second["id"]) is True and log.remove(second["id"]) is False
    assert [e["n"] for e in EventLog(path, 90, 1000).entries] == [0, 2]
    assert log.clear("alice") == 2
    [entry] = EventLog(path, 90, 1000).entries
    assert (entry["kind"], entry["action"], entry["entries"], entry["user"]) == ("log", "cleared", 2, "alice")
    assert first["id"] != third["id"] != entry["id"]


def test_log_add_appends_one_line(tmp_path, monkeypatch):
    """Adding an entry appends one line; the file is not rewritten."""
    path = tmp_path / "events.json"
    log = EventLog(path, 90, 1000)
    log.add("check", result="first")
    rewrites = []
    monkeypatch.setattr(log, "_compact", lambda: rewrites.append(1))
    before = path.read_text()
    log.add("check", result="second")
    assert rewrites == [] and path.read_text().startswith(before) and len(path.read_text().splitlines()) == 2


def test_log_is_compacted_after_the_slack(tmp_path, monkeypatch):
    """At the size limit dropped entries stay in the file until COMPACT_SLACK is exceeded;
    then the file is rewritten with the kept entries only."""
    import events

    monkeypatch.setattr(events, "COMPACT_SLACK", 3)
    path = tmp_path / "events.json"
    log = EventLog(path, 90, 100)
    for i in range(104):
        log.add("check", n=i)
        assert len(path.read_text().splitlines()) <= 100 + 3
    assert len(log.entries) == 100 and log.entries[0]["n"] == 4
    assert [json.loads(line)["n"] for line in path.read_text().splitlines()][-100:] == list(range(4, 104))
    assert [e["n"] for e in EventLog(path, 90, 100).entries] == list(range(4, 104))


def test_log_skips_a_damaged_line(tmp_path):
    """A line cut off by a power loss is skipped and dropped by the next rewrite."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    good = {"ts": now, "kind": "check", "ok": True, "severity": "success"}
    path.write_text(json.dumps(good) + "\n" + '{"ts": 1, "kind": "che')
    log = EventLog(path, 90, 1000)
    assert without_id(log.entries) == [good]
    assert without_id([json.loads(line) for line in path.read_text().splitlines()]) == [good]


# ---------------------------------------------------------------- State file: backup and recovery


def firmware_files():
    """Names of the files in the firmware store."""
    return sorted(p.name for p in data_paths.FW_DIR.iterdir())


async def test_every_save_keeps_the_previous_state_as_backup(mgr, net):
    """state.bak is the state of the save before the last one; no temporary file stays."""
    await mgr.scan()
    before = data_paths.STATE_FILE.read_text()
    mgr.devices[A]["name"] = "Renamed"
    assert mgr.save()
    assert data_paths.STATE_FILE.with_suffix(".bak").read_text() == before
    assert json.loads(data_paths.STATE_FILE.read_text())["devices"][A]["name"] == "Renamed"
    assert not data_paths.STATE_FILE.with_suffix(".tmp").exists()


DEEP = "[" * 100_000 + "]" * 100_000  # JSON nested far deeper than the parser can follow


@pytest.mark.parametrize("damage", ["{ truncated", "", "[]", '{"devices": [], "firmware": {}}', '{"firmware": {"x": 1}}',
                                    DEEP])
async def test_damaged_state_loads_the_backup_and_keeps_the_store(mgr, net, damage):
    """An unreadable state file – also one whose device list or store registry is
    not usable – is set aside; the backup is loaded and the firmware files stay."""
    await mgr.scan()
    mgr.save()  # the backup now holds the checked devices and the store registry
    files = firmware_files()
    assert files
    data_paths.STATE_FILE.write_text(damage)
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert set(m.devices) == set(mgr.devices) and set(m.firmware) == set(mgr.firmware)
    assert not m.first_start_open and not m.unknown_files
    assert "backup of the previous save was loaded" in m.public_state()["storage_error"]
    assert data_paths.STATE_FILE.with_suffix(".damaged").read_text() == damage
    m.cleanup_firmware()
    assert firmware_files() == files
    # The next save writes a state file again and leaves the good backup untouched
    backup = data_paths.STATE_FILE.with_suffix(".bak").read_text()
    assert m.save() and data_paths.STATE_FILE.with_suffix(".bak").read_text() == backup
    assert set(json.loads(data_paths.STATE_FILE.read_text())["firmware"]) == set(files)


async def test_missing_state_with_backup_is_no_fresh_installation(mgr, net):
    """Stopped between the two renames of a save: the backup is loaded, the
    first-start question is not asked."""
    await mgr.scan()
    mgr.save()
    data_paths.STATE_FILE.unlink()
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert set(m.devices) == set(mgr.devices) and not m.first_start_open
    assert m.public_state()["storage_error"]


async def test_no_readable_state_never_deletes_firmware(mgr, net):
    """State file and backup unreadable: the app starts without devices, but the
    firmware files – unknown to the empty registry – are kept and listed as unknown
    files (their content proves no firmware ID here), also after restarts."""
    await mgr.scan()
    mgr.save()
    files = firmware_files()
    data_paths.STATE_FILE.write_text("{ truncated")
    data_paths.STATE_FILE.with_suffix(".bak").write_text("")
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    await m.adopt_files()
    assert m.devices == {} and m.firmware == {} and set(m.unknown_files) == set(files) and not m.first_start_open
    assert "no backup could be loaded" in m.public_state()["storage_error"]
    m.cleanup_firmware()
    assert firmware_files() == files
    m._registry, m.notify, m.changelogs.refresh = mgr._registry, mgr.notify, net.refresh
    m._ha_setup_state = mgr._ha_setup_state
    m._battery_devices = mgr._battery_devices
    m._area_registry = net.area_registry
    assert await m.scan() is True  # downloads the offered version again: listed once more
    assert firmware_files() == files and set(m.firmware) == set(files) and not m.unknown_files
    restarted = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert restarted.public_state()["storage_error"] is None
    (data_paths.FW_DIR / ("b" * 64 + ".zip")).write_bytes(b"unlisted")
    restarted.cleanup_firmware()
    assert ("b" * 64 + ".zip") in firmware_files() and ("b" * 64 + ".zip") in restarted.unknown_files


async def test_unknown_files_are_kept_and_listed_when_no_download_runs(mgr, net):
    """Housekeeping: a file the registry does not know is never removed; it is listed
    as unknown file – but not while a check downloads, when a finished file may not be
    registered yet."""
    await mgr.scan()
    stray = data_paths.FW_DIR / ("c" * 64 + ".zip")
    stray.write_bytes(b"x")
    mgr._downloads_running = 1
    mgr.cleanup_firmware()
    assert stray.exists() and stray.name not in mgr.unknown_files
    mgr._downloads_running = 0
    mgr.cleanup_firmware()
    assert stray.exists() and mgr.unknown_files == {stray.name: 1}
    [entry] = [f for f in mgr.firmware_list() if f.get("unknown")]
    assert entry == {"name": stray.name, "unknown": True, "size": 1, "deletable": True, "locked": None}


def test_log_skips_entries_without_a_numeric_time(tmp_path):
    """A log line whose time is no number, and a file that is no text, do not stop
    the start; the usable entries are kept."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    lines = [{"ts": now, "kind": "check", "ok": True}, {"ts": "yesterday", "kind": "check"}, {"ts": True, "kind": "check"},
             {"kind": "check"}, {"ts": now + 0.5, "kind": "upload", "ok": True}]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert [e["kind"] for e in EventLog(path, 90, 1000).entries] == ["check", "upload"]
    path.write_bytes(b"\xff\xfe\x00binary")
    assert EventLog(path, 90, 1000).entries == []


def test_credentials_write_error_is_reported(tmp_path):
    """A password file that cannot be written raises an error with a readable text
    (never silently); the previous file stays as it was."""
    from shelly import DeviceAuth, ShellyError

    path = tmp_path / "c.json"
    creds = Credentials(path)
    creds.store(A, DeviceAuth(gen=1, password="first"))
    saved = path.read_text()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    path.unlink()
    path.mkdir()  # a directory in its place: the rename fails
    with pytest.raises(ShellyError, match="could not be saved"):
        creds.store(A, DeviceAuth(gen=1, password="second"))
    assert not path.with_suffix(".tmp").exists() and "first" in saved


def test_log_mark_grows_within_one_second(tmp_path, monkeypatch):
    """The mark of the newest entry (Logs tab: reload and unread dot) grows with every
    entry, also for two entries written in the same second."""
    log = events.EventLog(tmp_path / "events.json")
    assert log.latest() == 0
    monkeypatch.setattr(events.time, "time", lambda: 1000.0)
    log.add("check")
    first = log.latest()
    log.add("check")
    assert log.latest() == first + 1 == 1000 * 1000 + 2
    monkeypatch.setattr(events.time, "time", lambda: 1001.0)
    log.add("check")
    assert log.latest() == 1001 * 1000 + 1


# ---------------------------------------------------------------- Certificate pins of devices reached over HTTPS

PIN_A, PIN_B = "ab" * 32, "cd" * 32  # stored SHA-256 pins (hex)


async def test_certificate_data_is_checked_at_the_start_and_fills_the_pins(net, caplog):
    """Stored pins (tls) and certificates of a failed attempt (tls_seen) of a damaged shape
    are dropped at the start with a warning; the valid pins fill the pin registry."""
    seen = {"sha256": PIN_B, "issuer": "CN=x", "not_before": "2025-01-01", "not_after": None, "at": 5}
    devices = {
        A: {"name": "K", "origin": "https://192.168.1.10:443", "tls": {"sha256": PIN_A, "since": "2026-11-30"},
            "tls_seen": seen},
        B: {"name": "H", "origin": "https://192.168.1.11:443", "tls": {"sha256": "AB" * 32, "since": "2026-11-30"},
            "tls_seen": {**seen, "at": "now"}},
        C: {"name": "G", "origin": "https://192.168.1.12:443", "tls": {"sha256": PIN_B, "since": "today"}},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices}))
    with caplog.at_level("WARNING", logger="sfm.manager"):
        m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["tls"]["sha256"] == PIN_A and m.devices[A]["tls_seen"] == seen
    assert "tls" not in m.devices[B] and "tls_seen" not in m.devices[B] and "tls" not in m.devices[C]
    assert sum("damaged certificate data" in r.getMessage() for r in caplog.records) == 3
    assert device_tls.pin_for("https://192.168.1.10:443").digests == {bytes.fromhex(PIN_A)}
    assert device_tls.pin_for("https://192.168.1.11:443") is None
    assert manager_core.cert_state(m.devices[A]) == manager_core.CERT_STATE_CHANGED
    assert manager_core.cert_state(m.devices[B]) == manager_core.CERT_STATE_UNTRUSTED
    assert "tls" not in json.dumps(m.public_state()["devices"][0]["cert"])  # the view, never the raw fields


async def test_stored_address_outside_the_local_network_is_dropped(net, caplog):
    """A stored device address (origin) that is not an IP address inside the private
    networks is dropped at the start with a warning – a full check never contacts it; the
    next check takes the address of the device registry again."""
    devices = {
        A: {"name": "K", "origin": "http://192.168.1.10"},
        B: {"name": "H", "origin": "http://203.0.113.5:80"},
        C: {"name": "G\nfake", "origin": "http://shelly.example"},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices}))
    with caplog.at_level("WARNING", logger="sfm.manager"):
        m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["origin"] == "http://192.168.1.10" and "origin" not in m.devices[B]
    assert "origin" not in m.devices[C]
    assert sum("stored address outside the local network" in r.getMessage() for r in caplog.records) == 2


async def test_https_off_and_download_records_are_checked_at_the_start(net, caplog):
    """A damaged marker of HTTPS switched off (https_off) or recorded complete download
    (served_ok, last_download) is dropped at the start; valid ones are kept."""
    url = OPTIONS["download_base_url"]
    devices = {
        A: {"name": "K", "origin": "https://192.168.1.10:443", "tls": {"sha256": PIN_A, "since": "2026-11-30"},
            "https_off": {"at": 7}, "served_ok": {"at": 5, "url": url}},
        B: {"name": "H", "origin": "https://192.168.1.11:443", "https_off": {"at": "now"}, "served_ok": {"at": 5}},
        C: {"name": "G", "served_ok": {"at": 5, "url": url, "device": "G"}},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices, "last_download": {"at": 5, "url": url}}))
    with caplog.at_level("WARNING", logger="sfm.manager"):
        m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["https_off"] == {"at": 7} and m.devices[A]["served_ok"] == {"at": 5, "url": url}
    assert manager_core.cert_state(m.devices[A]) == manager_core.CERT_STATE_HTTPS_OFF
    assert "https_off" not in m.devices[B] and "served_ok" not in m.devices[B] and "served_ok" not in m.devices[C]
    assert m.last_download is None  # without the device name
    data_paths.STATE_FILE.write_text(json.dumps({"devices": {}, "last_download": {"at": 5, "url": url, "device": "K"}}))
    assert manager.Manager(dict(OPTIONS), session=None, token="t").last_download == {"at": 5, "url": url, "device": "K"}


async def test_a_pinned_device_at_an_http_origin_gets_its_https_address_at_the_start(net):
    """A state of an older version with a pinned device at an http origin (it moved and did
    not answer there): the origin becomes https://<ip>:443 with the pin and the marker
    new_ip (a refusal there is HTTPS_GONE); a device without a pin keeps its http origin,
    a damaged marker new_ip is dropped."""
    devices = {
        A: {"name": "K", "origin": "http://192.168.1.10", "tls": {"sha256": PIN_A, "since": "2026-11-30"}},
        B: {"name": "H", "origin": "http://192.168.1.11:80", "new_ip": {"at": "now"}},
    }
    data_paths.STATE_FILE.write_text(json.dumps({"devices": devices}))
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert m.devices[A]["origin"] == "https://192.168.1.10:443" and m.devices[A]["new_ip"]["at"] > 0
    assert device_tls.pin_for("https://192.168.1.10:443").digests == {bytes.fromhex(PIN_A)}
    assert m.devices[B]["origin"] == "http://192.168.1.11:80" and "new_ip" not in m.devices[B]


async def test_one_origin_gets_the_pin_of_the_listed_device_then_the_latest(mgr):
    """Several devices on one origin: a listed device wins over a removed one, then the
    pin trusted last; an origin no device has any more loses its pin."""
    origin = "https://192.168.1.10:443"
    mgr.devices = {
        A: {"origin": origin, "tls": {"sha256": PIN_A, "since": "2026-12-01"}, "removed": 5},
        B: {"origin": origin, "tls": {"sha256": PIN_B, "since": "2026-11-01"}},
    }
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin).digests == {bytes.fromhex(PIN_B)}
    mgr.devices[A].pop("removed")
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin).digests == {bytes.fromhex(PIN_A)}
    mgr.devices[A]["origin"] = mgr.devices[B]["origin"] = "http://192.168.1.10"
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin) is None


async def test_listed_device_without_a_pin_leaves_its_origin_without_one(mgr):
    """A listed device without a pin wins its origin over a removed device with one: the
    origin gets no pin, so nothing is sent under the removed device's pin; a listed device
    with a pin still wins over a listed one without."""
    origin = "https://192.168.1.10:443"
    mgr.devices = {
        A: {"origin": origin, "tls": {"sha256": PIN_A, "since": "2026-12-01"}, "removed": 5},
        B: {"origin": origin},
    }
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin) is None
    mgr.devices[A].pop("removed")
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin).digests == {bytes.fromhex(PIN_A)}


async def test_pin_trusted_last_wins_on_the_same_day(mgr):
    """Two listed devices on one origin trusted on the same day: the pin trusted last (at)
    wins whatever the order of the devices; a pin stored without a time ranks below."""
    origin = "https://192.168.1.10:443"
    mgr.devices = {
        A: {"origin": origin, "tls": {"sha256": PIN_A, "since": "2026-11-30", "at": 200}},
        B: {"origin": origin, "tls": {"sha256": PIN_B, "since": "2026-11-30", "at": 100}},
        C: {"origin": origin, "tls": {"sha256": "ef" * 32, "since": "2026-11-30"}},
    }
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin).digests == {bytes.fromhex(PIN_A)}
    mgr.devices[B]["tls"]["at"] = 300
    mgr._rebuild_pins()
    assert device_tls.pin_for(origin).digests == {bytes.fromhex(PIN_B)}


async def test_pin_accepted_drops_the_changed_certificate_only_under_the_own_pin(mgr):
    """A request that succeeded drops the certificate of a failed attempt only when the pin
    of the origin is the device's own (not the pin of another device on that origin)."""
    origin = "https://192.168.1.10:443"
    seen = {"sha256": "ef" * 32, "issuer": None, "not_before": None, "not_after": None, "at": 5}
    mgr.devices = {
        A: {"origin": origin, "tls": {"sha256": PIN_A, "since": "2026-11-30", "at": 1}, "tls_seen": dict(seen)},
        B: {"origin": origin, "tls": {"sha256": PIN_B, "since": "2026-11-30", "at": 2}, "tls_seen": dict(seen)},
    }
    mgr._rebuild_pins()
    for dev in mgr.devices.values():
        mgr._pin_accepted(dev)
    assert "tls_seen" in mgr.devices[A] and "tls_seen" not in mgr.devices[B]


@pytest.mark.parametrize("pin, valid", [
    ({"sha256": PIN_A, "since": "2026-11-30"}, True),
    ({"sha256": PIN_A, "since": "2026-11-30", "at": 1764500000}, True),
    ({"sha256": PIN_A, "since": "2026-11-30", "at": True}, False),
    ({"sha256": PIN_A, "since": "2026-11-30", "at": -1}, False),
    ({"sha256": PIN_A, "since": "2026-11-30", "at": "now"}, False),
    ({"sha256": PIN_A, "since": "2026-11-30", "x": 1}, False),
])
def test_pin_shape(pin, valid):
    """A stored pin: SHA-256 and date, optionally the time it was trusted (seconds)."""
    assert manager_core.valid_pin(pin) is valid


async def test_merged_second_entry_hands_over_its_pin_and_forget_drops_it(mgr, net):
    """A second registry entry of the same Shelly that is merged hands its pin to the kept
    entry if that has none; "Remove from list" drops the pin from the registry."""
    await mgr.scan()
    second = "0" * 31 + "e"
    net.extra_registry.append({"id": second, "name": "Garage", "identifiers": [["shelly", second]],
                               "configuration_url": "http://192.168.1.12/", "connections": [["mac", "aa-bb-cc-00-00-0c"]]})
    mgr.devices[C].update(last_success=300)
    mgr.devices[second] = {"name": "Garage", "mac": "AABBCC00000C", "last_success": 200,
                           "origin": "https://192.168.1.12:443", "tls": {"sha256": PIN_A, "since": "2026-11-30"}}
    await mgr.scan()
    kept = mgr.devices[C]
    assert second not in mgr.devices and kept["tls"] == {"sha256": PIN_A, "since": "2026-11-30"}
    assert kept["origin"] == "https://192.168.1.12:443"  # a pinned device never stays at its http address
    assert device_tls.pin_for("https://192.168.1.12:443") is not None
    net.extra_registry.clear()
    net.removed.add(C)
    await mgr.scan()
    assert kept["removed"] and device_tls.pin_for("https://192.168.1.12:443") is not None
    mgr.forget_device(C, confirm=True, user="u")
    assert device_tls.pin_for("https://192.168.1.12:443") is None


async def test_times_of_the_state_file_must_be_finite_and_in_range(mgr, net):
    """State file: a time that is NaN, infinite or far beyond any date (1e300, a number with
    30 digits) never breaks /api/state – last check, scheduled installation, recorded
    download and schedule times are dropped at the start; other numbers that are not finite
    are read as null, so the answer stays valid JSON."""
    await mgr.scan()
    mgr.save()
    state = json.loads(data_paths.STATE_FILE.read_text())
    state["last_scan"] = float("nan")
    state["devices"][A]["planned"] = {"at": 1e300, "sha256": "a" * 64}
    state["devices"][B]["planned"] = {"at": 1_900_000_000, "on": 1e300, "sha256": "a" * 64}
    state["devices"][C]["served_ok"] = {"at": 10**30, "url": OPTIONS["download_base_url"]}
    state["devices"][A]["rssi"] = float("-inf")
    state["last_download"] = {"at": 10**30, "url": OPTIONS["download_base_url"], "device": "Hall"}
    schedule = {**timetable.validate({"name": "Night restart", "action": "restart", "time": "03:00", "pause": 0,
                                      "repeat": {"kind": "daily"}, "devices": "all"}, None),
                "id": "a" * 12, "anchor": None, "next": 1_900_000_000, "last": None}
    state["schedules"] = [schedule, {**schedule, "id": "b" * 12, "next": 1e300}]
    data_paths.STATE_FILE.write_text(json.dumps(state))  # NaN and Infinity as Python writes them
    m = manager.Manager(dict(OPTIONS), session=None, token="t")
    view = m.public_state()
    json.dumps(view, allow_nan=False)  # valid JSON for the browser
    assert view["last_scan"] is None and m.devices[A]["rssi"] is None
    assert "planned" not in m.devices[A] and "planned" not in m.devices[B]
    assert m.last_download is None and "served_ok" not in m.devices[C]
    assert [item["id"] for item in m.schedules] == ["a" * 12]  # the damaged one is dropped with a warning


@pytest.mark.parametrize("ts", ["1e300", "NaN", "Infinity", "100000000000000000000000000000"])
def test_log_entry_with_an_unusable_time_is_dropped(tmp_path, ts):
    """Activity log: an entry whose time is not finite or beyond any date is dropped (the
    mark of the newest entry and the Logs tab never see it); a line nested too deeply too."""
    path = tmp_path / "events.json"
    now = int(datetime.now(UTC).timestamp())
    path.write_text(f'{{"ts": {now}, "kind": "check", "ok": true}}\n{{"ts": {ts}, "kind": "upload"}}\n{DEEP}\n')
    log = EventLog(path, 90, 1000)
    assert [e["kind"] for e in log.entries] == ["check"]
    assert log.latest() == now * 1000 + 1


def test_files_nested_too_deeply_do_not_stop_the_start(tmp_path, net):
    """Credentials, keys of device backups, changelog cache, settings file and the list of the
    backups nested too deeply count as unreadable files (as if damaged) instead of stopping
    the app; the list of the backups is then built again from the backup files."""
    path = tmp_path / "deep.json"
    path.write_text(DEEP)
    assert Credentials(path).entries == {}
    assert BackupKeys(path, lambda: None).entries == {}
    assert changelog.Changelogs(path).data == {}
    data_paths.SETTINGS_FILE.write_text(DEEP)
    assert app_options.read_settings() == (None, app_options.SETTINGS_DAMAGED)
    assert data_paths.SETTINGS_FILE.with_suffix(".damaged").read_text() == DEEP
    folder = tmp_path / "backups"
    store = BackupStore(folder)
    store.add({"id": "0" * 16, "mac": "AABBCC00000A", "gen": 2, "at": 1_700_000_000, "reason": "manual"}, {"config": {}})
    (folder / backup_store.INDEX).write_text(DEEP)
    assert [e["id"] for e in BackupStore(folder).entries] == ["0" * 16]


def test_changelog_fetch_time_beyond_any_date_is_not_recent(tmp_path):
    """Changelog cache: a fetch time beyond any date never counts as "fetched recently"."""
    path = tmp_path / "changelog.json"
    path.write_text(json.dumps({"2": {"fetched": 10**30, "versions": {}}}))
    assert not changelog.Changelogs(path)._recently_fetched(2, int(datetime.now(UTC).timestamp()))
