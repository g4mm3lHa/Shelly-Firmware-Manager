"""Default configurations: the copy of the whole setup a Shelly keeps itself (Sys.CreateDefaultConfig
with its own password, restart; Sys.ClearDefaultConfig without one) – detection and status at the
check, the options "Manage default configurations" and "Store passwords of default configurations",
set / replace / remove with the reboot-and-wait flow, the device's refusals (too big: -108, wrong
password), stored passwords, busy devices, the API (CSRF, no-store) and that the password never
reaches the state, the log or an answer.

No connection is opened: the Shellys are in-memory fakes (FakeShelly with defaults True)."""

import asyncio
import json

import data_paths
import manager_backups
import manager_checks
import manager_core
import pytest
import shelly
import shelly_backup
import shelly_net
from conftest import A, B, C
from events import EventLog
from fake_shelly import FakeShelly
from helpers import make_manager, web_client
from shelly import DeviceError, ShellyError

NEW = "2.2.0"  # first firmware whose default configuration the app uses
SECRET = "Def-Config pass 42"  # password of the default configurations in these tests
CERT_ONE = bytes(range(32))  # SHA-256 of the certificate an HTTPS test device presents


@pytest.fixture
def shellys(monkeypatch, net):
    """Fake Shellys by "http://<ip>" with short waits; every device request goes through the
    transport rules of the conftest (net.reach: an HTTPS device only at its https origin and
    only with its pin – nothing reaches the fake otherwise)."""
    devices = {}

    def device_at(origin):
        net.reach(origin)
        return devices[f"http://{shelly_net.origin_ip(origin)}"]

    async def rpc(_session, origin, method, params=None, _auth=None):
        return await device_at(origin).rpc(method, params)

    async def get(_session, origin, _path, _auth=None, _params=None):
        if device_at(origin).down:
            raise TimeoutError()
        return {}

    async def restart(_session, _gen, origin, _auth=None):
        device_at(origin).restart()

    monkeypatch.setattr(shelly, "device_rpc", rpc)
    monkeypatch.setattr(shelly, "device_get", get)
    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly_backup, "RESTART_FIRST_S", 0)
    monkeypatch.setattr(shelly_backup, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.3)
    return devices


@pytest.fixture
def one(shellys):
    """One Gen2+ fake with default configurations at the address of target()."""
    device = FakeShelly()
    device.defaults = True
    shellys["http://192.168.1.10"] = device
    return device


def target():
    return shelly_backup.Target(None, 2, "http://192.168.1.10", None)


async def checked_manager(net, shellys, **options):
    """A checked manager: Kitchen (A) and Hall (B) run firmware 2.2.0 with default
    configurations, Garage (C) runs 1.4.0 (none)."""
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
        device.defaults = device_id in (A, B)
        shellys[f"http://{ip}"] = device
    await m.scan()
    return m


def fake(shellys, net, device_id):
    return shellys[f"http://{net.devices[device_id][1]}"]


async def finished(mgr):
    for _ in range(300):
        await asyncio.sleep(0.01)
        if mgr.default_config_job and mgr.default_config_job["finished"]:
            return mgr.default_config_job
    raise AssertionError("not finished")


async def set_default(mgr, device_id, password=SECRET, user="alice"):
    mgr.reserve_default_config(device_id, password, True, user)
    await mgr.run_default_config()
    return mgr.default_config_job


def written_files():
    """Everything the app wrote to its data folder (state, log, passwords, backups)."""
    return b"".join(p.read_bytes() for p in data_paths.DATA_DIR.rglob("*") if p.is_file())


# ---------------------------------------------------------------- Device side (shelly_backup)


async def test_create_restarts_waits_and_confirms(one):
    """Sys.CreateDefaultConfig with the password, Shelly.Reboot, then Sys.GetStatus reports it."""
    steps = []
    view, seconds = await shelly_backup.default_config_create(target(), SECRET, steps.append)
    assert steps == ["request", "restart"] and one.restarts == 1 and seconds >= 1
    assert view["exists"] is True and view["created"] == one.default_created and view["max_size"] == 57_344
    assert one.default_params == [{"password": SECRET}]
    assert await shelly_backup.default_config_status(target()) == view


async def test_too_big_changes_nothing_and_names_the_numbers(one):
    """-108 "Not enough space (N > M bytes)": nothing changed, no restart, the device's numbers."""
    one.default_size = 61_234
    with pytest.raises(shelly_backup.DefaultConfigTooBig) as raised:
        await shelly_backup.default_config_create(target(), SECRET, lambda _s: None)
    assert (raised.value.needed, raised.value.limit) == (61_234, 57_344)
    assert "nothing was changed" in str(raised.value) and one.restarts == 0 and not one.default_exists


async def test_wrong_password_is_the_device_error(one):
    """Replace and remove need the first password: the device's refusal is raised, nothing changed."""
    await shelly_backup.default_config_create(target(), SECRET, lambda _s: None)
    created = one.default_created
    with pytest.raises(DeviceError, match="Wrong password"):
        await shelly_backup.default_config_create(target(), "other", lambda _s: None)
    with pytest.raises(DeviceError, match="Wrong password"):
        await shelly_backup.default_config_clear(target(), "other")
    assert one.restarts == 1 and one.default_exists and one.default_created == created
    await shelly_backup.default_config_clear(target(), SECRET)
    assert not one.default_exists and one.restarts == 1  # no restart for the removal


async def test_device_error_after_the_restart_and_silence(one, monkeypatch):
    one.default_error = "write failed"
    with pytest.raises(ShellyError, match="could not store the default configuration"):
        await shelly_backup.default_config_create(target(), SECRET, lambda _s: None)
    one.default_error = None
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.05)
    monkeypatch.setattr(one, "restart", lambda: setattr(one, "uptime", 0))  # restarts, stores nothing
    with pytest.raises(ShellyError, match="reported no new default configuration"):
        await shelly_backup.default_config_create(target(), SECRET, lambda _s: None)
    monkeypatch.setattr(one, "restart", lambda: setattr(one, "down", True))  # does not come back
    with pytest.raises(ShellyError, match="did not come back"):
        await shelly_backup.default_config_create(target(), SECRET, lambda _s: None)


def test_status_view_and_device_error_code():
    assert shelly_backup.default_config_view({"exists": True, "created": 1.5e9, "error": "", "max_size": 100}) == {
        "exists": True, "created": 1_500_000_000, "error": None, "max_size": 100}
    assert shelly_backup.default_config_view(None) is None
    too_big = shelly_backup.DefaultConfigTooBig("Not enough space (61234 > 57344 bytes)")
    assert (too_big.needed, too_big.limit) == (61234, 57344)
    unknown = shelly_backup.DefaultConfigTooBig("Not enough space")
    assert (unknown.needed, unknown.limit) == (None, None)


async def test_rpc_errors_carry_the_device_code(monkeypatch):
    """The transport raises a device error with its code (DeviceError, still a ShellyError)."""
    async def call(*_a, **_k):
        return 200, {"error": {"code": -108, "message": "Not enough space (2 > 1 bytes)"}}

    monkeypatch.setattr(shelly, "_call", call)
    with pytest.raises(DeviceError) as raised:
        await shelly.device_rpc(None, "http://192.168.1.10", "Sys.CreateDefaultConfig", {"password": "x"})
    assert raised.value.code == -108 and raised.value.detail == "Not enough space (2 > 1 bytes)"
    assert isinstance(raised.value, ShellyError) and "(code -108)" in str(raised.value)


# ---------------------------------------------------------------- Manager


async def test_detection_and_status_at_the_check_shown_regardless_of_the_option(net, shellys):
    """The check detects the support once per firmware and reads the status at every check;
    the state shows it while the option is off, but every change is refused then."""
    mgr = await checked_manager(net, shellys)
    views = {d["id"]: d["default_config"] for d in mgr.public_state()["devices"]}
    assert views[A]["supported"] is True and views[A]["exists"] is False and views[A]["max_size"] == 57_344
    assert views[C]["supported"] is False and views[C]["exists"] is None
    kitchen = fake(shellys, net, A)
    kitchen.default_exists, kitchen.default_created, kitchen.default_password = True, 1_700_000_000, SECRET
    lists = kitchen.calls.count("Shelly.ListMethods")
    await mgr.check_device(A)
    assert kitchen.calls.count("Shelly.ListMethods") == lists  # known for this firmware
    view = mgr.default_config_view(A, mgr.devices[A])
    assert view["exists"] is True and view["created"] == 1_700_000_000 and view["password_stored"] is False
    state = mgr.public_state()
    assert state["default_config_manage"] is False and state["default_config_passwords_store"] is False
    assert state["default_config_job"] is None
    with pytest.raises(ShellyError, match="not managed"):
        mgr.reserve_default_config(A, SECRET, True, "alice")
    with pytest.raises(ShellyError, match="not managed"):
        await mgr.remove_default_config(A, SECRET, "alice")
    assert kitchen.default_params == []


async def test_set_replace_and_remove(net, shellys):
    """Set (restart, confirmed), replace with the same password, remove without a restart –
    each logged without the password; the password is written nowhere."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    with pytest.raises(ValueError, match="not acknowledged"):
        mgr.reserve_default_config(A, SECRET, False, "alice")
    with pytest.raises(ValueError, match="Enter the password"):
        mgr.reserve_default_config(A, None, True, "alice")
    with pytest.raises(ShellyError, match="cannot keep"):
        mgr.reserve_default_config(C, SECRET, True, "alice")
    mgr.reserve_default_config(A, SECRET, True, "alice")
    assert mgr.device_busy(A) == manager_core.BLOCK_RESTARTING  # nothing else reaches it meanwhile
    with pytest.raises(ShellyError, match="being changed"):
        mgr.reserve_default_config(B, SECRET, True, "alice")
    await mgr.run_default_config()
    job = mgr.default_config_job
    assert job["ok"] is True and job["replace"] is False and job["back_s"] >= 1 and job["created"] == kitchen.default_created
    assert kitchen.restarts == 1 and mgr.device_busy(A) is None and job["stored"] is False
    assert mgr.default_config_view(A, mgr.devices[A])["exists"] is True
    assert "user" not in mgr.public_state()["default_config_job"]
    mgr.clear_default_config_job()
    assert mgr.default_config_job is None
    job = await set_default(mgr, A)
    assert job["ok"] is True and job["replace"] is True and kitchen.restarts == 2
    view = await mgr.remove_default_config(A, SECRET, "alice")
    assert view["exists"] is False and kitchen.restarts == 2 and not kitchen.default_exists
    events = [e["event"] for e in mgr.events.entries if str(e.get("event", "")).startswith("default")]
    assert events == ["default_set", "default_set", "default_removed"]
    mgr.save()
    assert SECRET.encode() not in written_files()
    assert SECRET not in json.dumps(mgr.public_state()) and SECRET not in json.dumps(mgr.events.entries)


async def test_too_big_and_wrong_password_in_the_job(net, shellys):
    """The device's refusals end the job with its text: nothing changed, no restart."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    kitchen.default_size = 61_234
    job = await set_default(mgr, A)
    assert job["ok"] is False and job["too_big"] == {"needed": 61_234, "limit": 57_344} and kitchen.restarts == 0
    failed = mgr.events.entries[-1]
    assert failed["event"] == "default_failed" and failed["severity"] == "warning"
    kitchen.default_size = 100
    kitchen.default_exists, kitchen.default_created, kitchen.default_password = True, 1_700_000_000, "Pw-first-77"
    mgr.devices[A]["default_config"]["status"]["exists"] = True
    job = await set_default(mgr, A, password="Pw-guess-99")
    assert job["ok"] is False and "Wrong password" in job["error"] and job["too_big"] is None
    assert kitchen.restarts == 0 and kitchen.default_created == 1_700_000_000
    with pytest.raises(ShellyError, match="Wrong password"):
        await mgr.remove_default_config(A, "Pw-guess-99", "alice")
    assert kitchen.default_exists and mgr.events.entries[-1]["event"] == "default_remove_failed"
    assert "Pw-guess-99" not in json.dumps(mgr.events.entries) and "Pw-first-77" not in json.dumps(mgr.public_state())


async def test_stored_password_is_used_automatically_and_the_option_off_deletes_it(net, shellys):
    """With both options on, a typed password is stored encrypted after success; replacing
    and removing use it without input. Switching either option off deletes every stored
    password (logged with the count); so does the start while the option is off."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    job = await set_default(mgr, A)
    assert job["stored"] is True and mgr.default_config_passwords.get(A) == SECRET
    raw = data_paths.DEFAULT_CONFIG_PASSWORDS_FILE.read_bytes()
    assert SECRET.encode() not in raw and oct(data_paths.DEFAULT_CONFIG_PASSWORDS_FILE.stat().st_mode & 0o777) == "0o600"
    assert mgr.default_config_view(A, mgr.devices[A])["password_stored"] is True
    job = await set_default(mgr, A, password=None)  # replace: the stored password, no input
    assert job["ok"] is True and job["stored"] is True and kitchen.default_params[-1] == {"password": SECRET}
    await mgr.remove_default_config(A, None, "alice")
    assert not kitchen.default_exists and not mgr.default_config_passwords.has(A)
    await set_default(mgr, A)
    await set_default(mgr, B)
    assert hall.default_exists and len(mgr.default_config_passwords.entries) == 2
    await mgr.save_options({"default_config_passwords_store": False}, "alice")
    assert not mgr.default_config_passwords.entries
    deleted = [e for e in mgr.events.entries if e.get("event") == "default_passwords_deleted"]
    assert deleted[-1]["count"] == 2
    with pytest.raises(ValueError, match="Enter the password"):
        mgr.reserve_default_config(A, None, True, "alice")
    await mgr.save_options({"default_config_passwords_store": True}, "alice")
    await set_default(mgr, A)
    assert mgr.default_config_passwords.has(A)
    await mgr.save_options({"default_config_manage": False}, "alice")  # managing off: stored passwords go too
    assert not mgr.default_config_passwords.entries and mgr.public_state()["default_config_passwords_store"] is False
    mgr.default_config_passwords.store(A, SECRET)  # left over while the option was off (settings file)
    await mgr.start_timetable()
    assert not mgr.default_config_passwords.entries


async def test_password_rules_of_the_device_passwords(net, shellys):
    """A typed password follows the rule of the Gen2+ device passwords (credentials.validate_password):
    1 to 128 characters, spaces count, no control characters; refused before anything is reserved."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    for bad, text in (("", "1–128 characters"), ("x" * 129, "1–128 characters"), (42, "1–128 characters"),
                      ("a\nb", "control characters"), ("a\x7fb", "control characters")):
        with pytest.raises(ValueError, match=text):
            mgr.reserve_default_config(A, bad, True, "alice")
        assert mgr.default_config_job is None and mgr.device_busy(A) is None
    assert (await set_default(mgr, A, password=" a b " + "x" * 123))["ok"] is True
    assert kitchen.default_params == [{"password": " a b " + "x" * 123}]


async def test_failed_restart_checks_the_device_after_a_wait(net, shellys, monkeypatch):
    """The restart step fails (the device came back without a new default configuration): the
    status is unknown, the device is released and at once reserved for a check ("waiting"),
    then checked after DEFAULT_CONFIG_RECHECK_S – which reads the status again."""
    monkeypatch.setattr(manager_backups, "DEFAULT_CONFIG_RECHECK_S", 0.2)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.05)
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    monkeypatch.setattr(kitchen, "restart", lambda: setattr(kitchen, "uptime", 0))  # restarts, stores nothing
    checks = len([e for e in mgr.events.entries if e["kind"] == "check"])
    mgr.reserve_default_config(A, SECRET, True, "alice")
    task = asyncio.create_task(mgr.run_default_config())
    job = await finished(mgr)
    assert job["ok"] is False and job["step"] == "restart" and "no new default configuration" in job["error"]
    assert mgr.default_config_view(A, mgr.devices[A])["exists"] is None
    assert A not in mgr.restarting and mgr.device_checks.get(A) == "queued"
    assert mgr.activity.get(A) == manager_core.ACTIVITY_WAITING
    await task
    assert A not in mgr.device_checks and A not in mgr.activity
    assert mgr.default_config_view(A, mgr.devices[A])["exists"] is False
    assert len([e for e in mgr.events.entries if e["kind"] == "check"]) == checks + 1


async def test_scheduled_check_waits_for_the_check_after_a_failed_restart(net, shellys, monkeypatch):
    """A scheduled check that falls due while only the check after a failed default
    configuration is reserved (or runs) waits for it and then runs – it is not cancelled."""
    monkeypatch.setattr(manager_backups, "DEFAULT_CONFIG_RECHECK_S", 0.3)
    monkeypatch.setattr(manager_checks, "RECHECK_POLL_S", 0.02)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.05)
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    monkeypatch.setattr(kitchen, "restart", lambda: setattr(kitchen, "uptime", 0))  # restarts, stores nothing
    mgr.reserve_default_config(A, SECRET, True, "alice")
    task = asyncio.create_task(mgr.run_default_config())
    await finished(mgr)
    assert mgr.device_checks.get(A) == "queued" and A in mgr._rechecks
    assert await asyncio.wait_for(mgr.scan(automatic=True), 10) is True
    assert task.done() and not mgr._rechecks and not mgr.device_checks
    checks = [e for e in mgr.events.entries if e["kind"] == "check"]
    assert not any(e.get("skipped") for e in checks) and checks[-1]["trigger"] == "scheduled"
    await task


async def test_failed_request_is_not_checked_again(net, shellys, monkeypatch):
    """A refusal before the restart (wrong password) changed nothing: no check follows."""
    monkeypatch.setattr(manager_backups, "DEFAULT_CONFIG_RECHECK_S", 30)
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    kitchen.default_exists, kitchen.default_created, kitchen.default_password = True, 1_700_000_000, "Pw-first-77"
    await mgr.check_device(A)
    job = await asyncio.wait_for(set_default(mgr, A, password="Pw-guess-99"), 5)
    assert job["ok"] is False and job["step"] == "request" and A not in mgr.device_checks


async def test_log_kind_config_and_entries_of_the_former_kind(net, shellys, tmp_path):
    """Default configurations are logged with the kind "config"; entries an earlier build
    logged as "backup" get that kind when the log is read (the file is rewritten once)."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    await set_default(mgr, A)
    await mgr.remove_default_config(A, SECRET, "alice")
    kinds = {(e["kind"], e["event"]) for e in mgr.events.entries if str(e.get("event", "")).startswith("default")}
    assert kinds == {("config", "default_set"), ("config", "default_removed")}
    path = tmp_path / "events.json"
    rows = [{"id": "0123456789ab", "ts": 1_700_000_000, "kind": "backup", "event": "default_set", "device": "Kitchen"},
            {"id": "0123456789ac", "ts": 1_700_000_001, "kind": "backup", "event": "stored", "device": "Kitchen"}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    log = EventLog(path, 100_000, 1000)
    assert [e["kind"] for e in log.entries] == ["config", "backup"]
    assert [json.loads(line)["kind"] for line in path.read_text().splitlines()] == ["config", "backup"]


async def test_result_belongs_to_the_starting_browser(net, shellys):
    """The random ID of the browser that started it is kept in the job (only that browser opens
    the result by itself); a malformed ID is refused before anything is reserved."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    for bad in ("x" * 32, "ab", 7, "A" * 32):
        with pytest.raises(ValueError, match="browser"):
            mgr.reserve_default_config(A, SECRET, True, "alice", bad)
        assert mgr.default_config_job is None and mgr.device_busy(A) is None
    client = "0123456789abcdef" * 2
    mgr.reserve_default_config(A, SECRET, True, "alice", client)
    await mgr.run_default_config()
    assert mgr.public_state()["default_config_job"]["client"] == client
    mgr.clear_default_config_job()
    assert (await set_default(mgr, A))["client"] is None


async def test_unknown_status_is_refused(net, shellys):
    """While the status was not read (failed read, unknown after a restart) neither setting
    nor replacing is offered: they differ in the password and the result."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    mgr.devices[A]["default_config"].pop("status")
    assert mgr.default_config_view(A, mgr.devices[A])["exists"] is None
    with pytest.raises(ShellyError, match="not known yet"):
        mgr.reserve_default_config(A, SECRET, True, "alice")
    assert mgr.default_config_job is None and mgr.device_busy(A) is None
    await mgr.check_device(A)
    assert (await set_default(mgr, A))["ok"] is True


async def test_typed_password_replaces_a_wrong_stored_one(net, shellys):
    """A stored password the device refuses (set anew outside this app): a typed one is used
    instead and stored after success. A device that reports no default configuration at a
    check has its stored password deleted."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen = fake(shellys, net, A)
    await set_default(mgr, A)
    kitchen.default_password = "Pw-outside-42"  # replaced in the Shelly web UI
    job = await set_default(mgr, A, password=None)
    assert job["ok"] is False and "Wrong password" in job["error"]
    with pytest.raises(ShellyError, match="Wrong password"):
        await mgr.remove_default_config(A, None, "alice")
    job = await set_default(mgr, A, password="Pw-outside-42")
    assert job["ok"] is True and job["stored"] is True and mgr.default_config_passwords.get(A) == "Pw-outside-42"
    kitchen.default_exists = False  # removed outside this app (button held for 30 seconds)
    await mgr.check_device(A)
    assert not mgr.default_config_passwords.has(A) and mgr.default_config_view(A, mgr.devices[A])["password_stored"] is False
    with pytest.raises(ValueError, match="Enter the password"):
        mgr.reserve_default_config(A, None, True, "alice")


async def test_busy_device_is_refused(net, shellys):
    """No default configuration while the device is installed, checked, backed up or restored,
    while a run of "Back up now" or a schedule runs, or while its certificate needs a review."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen = fake(shellys, net, A)
    mgr.installing.add(A)
    assert mgr.default_config_blocker(A) == manager_core.BLOCK_INSTALLING
    with pytest.raises(ShellyError, match="Installation in progress"):
        mgr.reserve_default_config(A, SECRET, True, "alice")
    with pytest.raises(ShellyError, match="Installation in progress"):
        await mgr.remove_default_config(A, SECRET, "alice")
    mgr.installing.discard(A)
    mgr.device_checks[A] = "queued"
    assert mgr.default_config_blocker(A) == manager_core.BLOCK_CHECKING
    del mgr.device_checks[A]
    mgr.restoring.add(A)
    assert mgr.default_config_blocker(A) == manager_core.BLOCK_RESTORING
    mgr.restoring.discard(A)
    mgr.restarting[A] = asyncio.Event()  # e.g. its device backup
    assert mgr.default_config_blocker(A) == manager_core.BLOCK_RESTARTING
    del mgr.restarting[A]
    mgr.reserve_backup_run([B], "app")
    assert mgr.default_config_blocker(A) == manager_core.BLOCK_BACKUP_RUN
    with pytest.raises(ShellyError, match="backup run"):
        mgr.reserve_default_config(A, SECRET, True, "alice")
    mgr.backup_job = None
    mgr.schedule_running = "Weekly"
    with pytest.raises(ShellyError, match="Weekly"):
        mgr.reserve_default_config(A, SECRET, True, "alice")
    mgr.schedule_running = None
    assert kitchen.default_params == [] and kitchen.restarts == 0
    assert {d["id"]: d["default_config_blocker"] for d in mgr.public_state()["devices"]}[A] is None


async def test_untrusted_certificate_is_refused(net, shellys):
    """A Shelly reached over HTTPS without a trusted certificate: refused before anything is
    sent; the device side itself never sends the password without the pin."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    hall, dev = fake(shellys, net, B), mgr.devices[B]
    net.https[B] = CERT_ONE  # the Shelly switched to HTTPS after its first check
    await mgr.check_device(B)
    hall.calls.clear()
    assert dev["origin"].startswith("https://") and manager_core.needs_review(dev)
    assert mgr.default_config_blocker(B) == manager_core.BLOCK_CERTIFICATE
    with pytest.raises(ShellyError, match="certificate"):
        mgr.reserve_default_config(B, SECRET, True, "alice")
    remote = shelly_backup.Target(None, 2, dev["origin"], None)
    with pytest.raises(shelly.CertificateUntrustedError):
        await shelly_backup.default_config_create(remote, SECRET, lambda _s: None)
    with pytest.raises(shelly.CertificateUntrustedError):
        await shelly_backup.default_config_clear(remote, SECRET)
    assert not hall.calls and hall.restarts == 0 and hall.default_params == []


# ---------------------------------------------------------------- API


async def test_http_routes_csrf_no_store_and_no_password(net, shellys, caplog):
    """The password reaches the app only in a POST with the CSRF token; no answer, the state
    or the log carries it; the answers are not cached."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    url = f"/api/devices/{A}/default-config"
    body = {"confirm": True, "acknowledged": True, "password": SECRET}
    try:
        assert (await c.post(url, json=body)).status == 403
        assert (await c.post(url + "/remove", json=body)).status == 403
        assert (await c.post(url, json={**body, "confirm": False}, headers=hdr)).status == 400
        assert (await c.post(url, json={**body, "acknowledged": False}, headers=hdr)).status == 400
        assert (await c.post(url, json={**body, "client": "not-an-id"}, headers=hdr)).status == 400
        assert (await c.post(url, json={**body, "password": "x" * 129}, headers=hdr)).status == 400
        assert (await c.post(f"/api/devices/{C}/default-config", json=body, headers=hdr)).status == 409
        r = await c.post(url, json={**body, "client": "ab" * 16}, headers=hdr)
        assert r.status == 200 and r.headers["Cache-Control"] == "no-store" and SECRET not in await r.text()
        assert (await c.post(url, json=body, headers=hdr)).status == 409  # one at a time
        job = await finished(mgr)
        assert job["ok"] is True
        state = await (await c.get("/api/state")).text()
        assert SECRET not in state and json.loads(state)["default_config_job"]["client"] == "ab" * 16
        assert (await c.post("/api/default-config/clear", json={})).status == 403
        assert (await c.post("/api/default-config/clear", json={}, headers=hdr)).status == 200
        assert mgr.default_config_job is None
        r = await c.post(url + "/remove", json={"confirm": True, "password": "wrong"}, headers=hdr)
        assert r.status == 409 and "Wrong password" in await r.text()
        r = await c.post(url + "/remove", json={"confirm": True, "password": SECRET}, headers=hdr)
        answer = await r.json()
        assert r.headers["Cache-Control"] == "no-store" and answer["default_config"]["exists"] is False
        assert SECRET not in json.dumps(answer)
        logs = await (await c.get("/api/logs")).text()
        assert SECRET not in logs and SECRET not in caplog.text
    finally:
        await c.close()
