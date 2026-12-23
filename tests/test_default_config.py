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
from shelly import DeviceError, ShellyError, UnsupportedError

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


async def test_firmware_that_dropped_the_method_is_not_possible(net, shellys, monkeypatch):
    """A device with a default configuration whose new firmware no longer lists the method:
    until its methods were asked for the status is unknown (never "cannot"); afterwards
    setting, replacing and removing are refused as not possible, a run skips it with the
    same reason, and the stored password stays."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen = fake(shellys, net, A)
    await set_default(mgr, A)
    mgr.clear_default_config_job()
    asked = len(kitchen.default_params)
    name, ip, _v, _o = net.devices[A]
    net.devices[A] = (name, ip, "2.2.2", "2.2.2")
    kitchen.defaults = False

    async def refused(text):
        """Setting, replacing (stored password) and removing are refused, a run skips the device."""
        for password in (SECRET, None):
            with pytest.raises(ShellyError, match=f"^{text}$"):
                mgr.reserve_default_config(A, password, True, "alice")
            with pytest.raises(ShellyError, match=f"^{text}$"):
                await mgr.remove_default_config(A, password, "alice")
        job = await default_run(mgr, [A])
        assert [(r["result"], r["detail"]) for r in job["results"]] == [("skipped", text)]
        mgr.clear_backup_run()
        assert mgr.default_config_view(A, mgr.devices[A])["password_stored"] is True
        assert mgr.default_config_passwords.get(A) == SECRET and len(kitchen.default_params) == asked

    async def no_answer(_target):
        raise ShellyError("busy")

    with monkeypatch.context() as unanswered:
        unanswered.setattr(shelly_backup, "listed_methods", no_answer)
        await mgr.check_device(A)
    assert mgr.devices[A]["version"] == "2.2.2" and mgr.default_config_view(A, mgr.devices[A])["supported"] is None
    await refused(manager_backups.DEFAULT_CONFIG_UNKNOWN)
    await mgr.check_device(A)
    view = mgr.default_config_view(A, mgr.devices[A])
    assert view["supported"] is False and view["exists"] is None
    await refused(shelly_backup.DEFAULT_CONFIG_UNSUPPORTED)


def saved(device_id, field):
    """A field of the device as the state file holds it."""
    return json.loads(data_paths.STATE_FILE.read_text())["devices"][device_id].get(field)


@pytest.mark.parametrize("way", ["replace", "typed", "remove", "run"])
async def test_method_lost_after_the_check_is_noted_and_keeps_the_password(net, shellys, way):
    """The device loses the method between its check and the request (new firmware
    meanwhile): replacing, removing and a run fail with "cannot keep a default
    configuration" and note it in the saved record – not supported, no status –, so the next
    try is refused without a request; no restart, the stored password stays, a typed one is
    not stored. The check with the new firmware asks for the methods again."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    await set_default(mgr, A)
    mgr.clear_default_config_job()
    kitchen.defaults = hall.defaults = False
    text = shelly_backup.DEFAULT_CONFIG_UNSUPPORTED
    lost = [A]
    if way == "remove":
        with pytest.raises(ShellyError, match=f"^{text}$"):
            await mgr.remove_default_config(A, None, "alice")
    elif way == "run":
        lost = [A, B]
        job = await default_run(mgr, lost)
        assert [(r["result"], r["detail"]) for r in job["results"]] == [("failed", text)] * 2
        mgr.clear_backup_run()
    else:
        job = await set_default(mgr, A, password="Typed-now-1" if way == "typed" else None)
        assert job["ok"] is False and job["error"] == text and job["step"] == "request"
        mgr.clear_default_config_job()
    for device_id in lost:
        view = mgr.default_config_view(device_id, mgr.devices[device_id])
        assert view["supported"] is False and view["exists"] is None and view["created"] is None
        record = saved(device_id, "default_config")
        assert record["ok"] is False and "status" not in record and record == mgr.devices[device_id]["default_config"]
    assert mgr.default_config_view(A, mgr.devices[A])["password_stored"] is True
    assert mgr.default_config_view(B, mgr.devices[B])["supported"] is (way != "run")
    assert mgr.native_support(mgr.devices[A]) is False and "recheck" not in mgr.devices[A]["native_backup"]
    calls = len(kitchen.calls)
    with pytest.raises(ShellyError, match=f"^{text}$"):
        mgr.reserve_default_config(A, None, True, "alice")
    with pytest.raises(ShellyError, match=f"^{text}$"):
        await mgr.remove_default_config(A, None, "alice")
    assert len(kitchen.calls) == calls and kitchen.restarts == 1 and hall.restarts == 0 and not mgr.device_checks
    assert mgr.default_config_passwords.get(A) == SECRET and not mgr.default_config_passwords.has(B)
    # A later firmware has the method again: the check asks and reads the status
    name, ip, _v, _o = net.devices[A]
    net.devices[A] = (name, ip, "2.2.3", "2.2.3")
    kitchen.defaults = True
    lists = kitchen.calls.count("Shelly.ListMethods")
    await mgr.check_device(A)
    view = mgr.default_config_view(A, mgr.devices[A])
    assert view["supported"] is True and view["exists"] is True and view["password_stored"] is True
    assert kitchen.calls.count("Shelly.ListMethods") == lists + 1


async def test_method_noted_as_lost_is_asked_for_again_at_the_same_version(net, shellys, monkeypatch):
    """A refusal as unknown that has passed at the next check (e.g. the former firmware is
    back): the check asks for the methods although the version is unchanged – also after a
    check whose question got no answer – and from then on once per firmware again."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen = fake(shellys, net, A)
    await set_default(mgr, A)
    mgr.clear_default_config_job()
    kitchen.defaults = False
    assert (await set_default(mgr, A, password=None))["ok"] is False
    kitchen.defaults = True

    async def no_answer(_target):
        raise ShellyError("busy")

    with monkeypatch.context() as unanswered:
        unanswered.setattr(shelly_backup, "listed_methods", no_answer)
        await mgr.check_device(A)
    assert mgr.default_config_view(A, mgr.devices[A])["supported"] is False
    lists = kitchen.calls.count("Shelly.ListMethods")
    for _ in range(2):
        await mgr.check_device(A)
        view = mgr.default_config_view(A, mgr.devices[A])
        assert mgr.devices[A]["version"] == NEW and view["supported"] is True and view["exists"] is True
        assert kitchen.calls.count("Shelly.ListMethods") == lists + 1
    # Still without the method: not possible, asked once as well
    mgr.clear_default_config_job()
    kitchen.defaults = False
    assert (await set_default(mgr, A, password=None))["ok"] is False
    for _ in range(2):
        await mgr.check_device(A)
        assert mgr.default_config_view(A, mgr.devices[A])["supported"] is False
        assert kitchen.calls.count("Shelly.ListMethods") == lists + 2
    assert mgr.default_config_passwords.get(A) == SECRET


@pytest.mark.parametrize("error", [
    DeviceError("Device reports: Resource unavailable (code -114)", -114, "Resource unavailable"),
    DeviceError("Device reports: Wrong password (code -103)", -103, "Wrong password"),
    UnsupportedError("Not supported by this device"),
    ShellyError("Invalid answer"),
    TimeoutError(),
], ids=["unavailable", "wrong-password", "other-method-unknown", "refused", "timeout"])
async def test_other_errors_leave_the_record_of_the_device_alone(net, shellys, monkeypatch, error):
    """Only "does not know the method" notes a default configuration as not supported: after
    any other error of setting, removing or a run the record is unchanged (UnsupportedError:
    the answer to another request than the one of the default configuration)."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    await set_default(mgr, A)
    mgr.clear_default_config_job()
    before = json.loads(json.dumps(mgr.devices[A]["default_config"]))
    assert before["ok"] is True and before["status"]["exists"] is True

    async def fails(*_args):
        raise error

    monkeypatch.setattr(shelly_backup, "default_config_create", fails)
    monkeypatch.setattr(shelly_backup, "default_config_clear", fails)
    assert (await set_default(mgr, A, password=None))["ok"] is False
    with pytest.raises(ShellyError):
        await mgr.remove_default_config(A, None, "alice")
    assert (await default_run(mgr, [A]))["results"][0]["result"] == "failed"
    assert mgr.devices[A]["default_config"] == before and mgr.default_config_passwords.get(A) == SECRET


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


# ---------------------------------------------------------------- run of default configurations ("Set default config")


async def default_run(mgr, devices, password=SECRET, user="alice"):
    """Reserve and carry out a run of default configurations; its job."""
    ids = mgr.reserve_backup_run(devices, manager_backups.KIND_DEFAULT_CONFIG, password=password, acknowledged=True)
    await mgr.run_backups(ids, user)
    return mgr.backup_job


async def test_run_sets_and_replaces_one_device_after_the_other(net, shellys, monkeypatch):
    """A run of default configurations (button "Set default config", route type default_config):
    one device after the other (each restarts once); a device without a default configuration
    takes the typed password, one with a default
    configuration is replaced with its stored password, a device that cannot keep one is
    skipped with the reason. Each device is logged with the kind "config"; the run writes
    no run entry. The typed password is stored afterwards (passwords are stored) and never
    reaches the job, the state, the log or a file unencrypted."""
    mgr = await checked_manager(net, shellys, default_config_manage=True, default_config_passwords_store=True)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    await set_default(mgr, A, password="Kitchen-first-1")
    mgr.clear_default_config_job()
    order, running = [], []
    create = shelly_backup.default_config_create

    async def serial(target, secret, step):
        """Records that no two devices are set at the same time, and what each got."""
        assert not running
        running.append(target.origin)
        try:
            return await create(target, secret, step)
        finally:
            running.pop()
            order.append(target.origin)

    monkeypatch.setattr(shelly_backup, "default_config_create", serial)
    before = len(mgr.events.entries)
    job = await default_run(mgr, [B, A, C])
    assert job["finished"] and job["kind"] == "default_config" and job["done"] == job["total"] == 3
    assert job["devices"] == [{"id": i, "name": mgr.devices[i]["name"]} for i in (B, A, C)]
    assert job["steps"] == {} and job["password_stored"] is True and mgr._run_password is None
    results = {r["id"]: r for r in job["results"]}
    assert [r["id"] for r in job["results"]] == [B, A, C] and len(order) == 2
    assert results[B]["result"] == "set" and results[B]["severity"] == "success" and results[B]["created"]
    assert results[A]["result"] == "replaced" and results[A]["detail"] == "" and results[A]["too_big"] is None
    assert results[C] == {"id": C, "device": mgr.devices[C]["name"], "result": "skipped", "severity": "warning",
                          "detail": shelly_backup.DEFAULT_CONFIG_UNSUPPORTED, "too_big": None, "created": None}
    assert hall.default_params == [{"password": SECRET}] and kitchen.default_params[-1] == {"password": "Kitchen-first-1"}
    assert hall.restarts == 1 and kitchen.restarts == 2 and mgr.default_config_passwords.get(B) == SECRET
    assert not mgr.restarting and mgr.default_config_view(B, mgr.devices[B])["exists"] is True
    logged = mgr.events.entries[before:]
    assert [(e["kind"], e["event"]) for e in logged] == [("config", "default_set")] * 2 + [("config", "default_failed")]
    assert [e["replaced"] for e in logged] == [False, True, False]
    mgr.save()
    assert SECRET not in json.dumps(mgr.public_state()) and SECRET not in json.dumps(mgr.events.entries)
    assert SECRET.encode() not in written_files()
    mgr.clear_backup_run()
    assert mgr.backup_job is None


async def test_run_skips_what_cannot_be_set_and_goes_on_after_a_failure(net, shellys):
    """Without stored passwords: a device whose default configuration is set is skipped
    (its password is not stored here), one whose status is unknown too, one that is busy
    as well; a device that refuses ("too big") fails on its own, the run goes on. The
    typed password is not stored (password_stored False)."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    await set_default(mgr, A)
    mgr.clear_default_config_job()
    job = await default_run(mgr, [A], password=None)  # nothing new: no password needed
    assert [r["result"] for r in job["results"]] == ["skipped"] and kitchen.restarts == 1
    assert job["results"][0]["detail"] == manager_backups.DEFAULT_CONFIG_NO_PASSWORD
    mgr.clear_backup_run()
    hall.default_size = 61_234
    job = await default_run(mgr, [B, A])
    assert job["password_stored"] is False and kitchen.restarts == 1 and hall.restarts == 0
    assert job["results"][1]["detail"] == manager_backups.DEFAULT_CONFIG_NO_PASSWORD
    failed = job["results"][0]
    assert failed["result"] == "failed" and failed["too_big"] == {"needed": 61_234, "limit": 57_344}
    assert failed["severity"] == "warning" and "nothing was changed" in failed["detail"]
    mgr.clear_backup_run()
    hall.default_size = 100
    mgr.devices[B]["default_config"].pop("status")
    job = await default_run(mgr, [B])
    assert job["results"][0]["detail"] == manager_backups.DEFAULT_CONFIG_UNKNOWN and hall.restarts == 0
    mgr.clear_backup_run()
    await mgr.check_device(B)
    mgr.restarting[B] = asyncio.Event()  # e.g. its own dialog sets it right now
    job = await default_run(mgr, [B])
    assert job["results"][0]["result"] == "skipped" and hall.restarts == 0 and B in mgr.restarting
    del mgr.restarting[B]
    mgr.clear_backup_run()
    assert not mgr.default_config_passwords.has(B)


async def test_run_is_refused_before_anything_is_reserved(net, shellys):
    """Refusals of a run of default configurations, in order: the option off, no list of
    device IDs ("all" included), no tick, no password while a device has none, a password
    against the rule of the device passwords; an unknown type names all three types."""
    mgr = await checked_manager(net, shellys)
    kind = manager_backups.KIND_DEFAULT_CONFIG
    with pytest.raises(ShellyError, match="Default configurations are not managed"):
        mgr.reserve_backup_run([A], kind, password=SECRET, acknowledged=True)
    await mgr.save_options({"default_config_manage": True}, "alice")
    for devices in ("all", [], [A, A], ["nope"], A):
        with pytest.raises(ValueError, match="^devices: a list of device IDs expected$"):
            mgr.reserve_backup_run(devices, kind, password=SECRET, acknowledged=True)
    for acknowledged in (None, False, "true"):
        with pytest.raises(ValueError, match="not acknowledged"):
            mgr.reserve_backup_run([A], kind, password=SECRET, acknowledged=acknowledged)
    with pytest.raises(ValueError, match="Enter the password"):
        mgr.reserve_backup_run([A, C], kind, acknowledged=True)
    with pytest.raises(ValueError, match="1–128 characters"):
        mgr.reserve_backup_run([A], kind, password="x" * 129, acknowledged=True)
    with pytest.raises(ValueError, match='^type: "app", "native" or "default_config" expected$'):
        mgr.reserve_backup_run([A], "config")
    assert mgr.backup_job is None and mgr._run_password is None
    assert mgr.reserve_backup_run([A], kind, password=SECRET, acknowledged=True) == [A]
    assert SECRET not in json.dumps(mgr.public_state())
    assert mgr.default_config_blocker(B) == manager_backups.BLOCK_BACKUP_RUN  # its own dialog waits for the run
    with pytest.raises(ShellyError):
        mgr.reserve_default_config(B, SECRET, True, "alice")


async def test_run_over_http_no_store_and_no_password(net, shellys):
    """POST /api/backups/run with type "default_config": CSRF, the refusals (400), the start
    (200, not cached) and no answer, the state or the log with the password."""
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    c = await web_client(mgr)
    hdr = {"X-CSRF-Token": c.csrf}
    body = {"devices": [A, B], "type": "default_config", "password": SECRET, "acknowledged": True}
    try:
        assert (await c.post("/api/backups/run", json=body)).status == 403
        for change in ({"acknowledged": False}, {"devices": "all"}, {"password": None}, {"type": "config"}):
            r = await c.post("/api/backups/run", json={**body, **change}, headers=hdr)
            assert r.status == 400 and r.headers["Cache-Control"] == "no-store" and SECRET not in await r.text()
        r = await c.post("/api/backups/run", json=body, headers=hdr)
        assert r.status == 200 and r.headers["Cache-Control"] == "no-store" and await r.json() == {"started": True,
                                                                                                    "total": 2}
        r = await c.post("/api/backups/run", json=body, headers=hdr)
        assert r.status == 409 and r.headers["Cache-Control"] == "no-store"
        for _ in range(300):
            await asyncio.sleep(0.01)
            if mgr.backup_job["finished"]:
                break
        state = await (await c.get("/api/state")).text()
        job = json.loads(state)["backup_job"]
        assert [r["result"] for r in job["results"]] == ["set", "set"] and SECRET not in state
        assert SECRET not in json.dumps(mgr.events.entries)
    finally:
        await c.close()


async def test_run_checks_a_device_again_that_failed_from_its_restart_on(net, shellys, monkeypatch):
    """A device of a run whose restart step fails: its status is unknown; the next device
    still gets its default configuration, and once the run has ended the failed device is
    checked again (as after its dialog), which reads the status again."""
    monkeypatch.setattr(manager_backups, "DEFAULT_CONFIG_RECHECK_S", 0.05)
    monkeypatch.setattr(shelly_backup, "NATIVE_WAIT_S", 0.05)
    mgr = await checked_manager(net, shellys, default_config_manage=True)
    kitchen, hall = fake(shellys, net, A), fake(shellys, net, B)
    monkeypatch.setattr(kitchen, "restart", lambda: setattr(kitchen, "uptime", 0))  # restarts, stores nothing
    checks = len([e for e in mgr.events.entries if e["kind"] == "check"])
    job = await default_run(mgr, [A, B])
    first, second = job["results"]
    assert first["result"] == "failed" and "no new default configuration" in first["detail"]
    assert second["result"] == "set" and hall.default_exists and job["finished"]
    assert A not in mgr.restarting and A not in mgr.device_checks
    assert mgr.default_config_view(A, mgr.devices[A])["exists"] is False  # read again by the check
    assert len([e for e in mgr.events.entries if e["kind"] == "check"]) == checks + 1
