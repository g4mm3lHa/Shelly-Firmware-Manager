"""App options: bounds, unknown keys, optional download_base_url.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import asyncio
import json
import re
from pathlib import Path

import aiohttp
import app_options
import data_paths
import manager
import manager_core
import pytest
from conftest import OPTIONS, A
from helpers import make_manager, web_client, without_url

ROOT = Path(__file__).resolve().parent.parent  # repository root
APP_DIR = ROOT / "shelly_firmware_manager"


def test_schedule_option_bounds():
    """Interval 1–30 days, time HH:MM, log limit 100–3000."""
    for key, value in (("check_interval_days", 0), ("check_interval_days", 31), ("check_time", "24:00"),
                       ("check_time", "2:45"), ("log_entry_limit", 99), ("log_entry_limit", 3001)):
        with pytest.raises(ValueError):
            app_options.merge(OPTIONS, {key: value})
    new, changed = app_options.merge(OPTIONS, {"check_interval_days": 30, "check_time": "23:59", "log_entry_limit": 3000})
    assert changed == ["check_interval_days", "check_time", "log_entry_limit"]


def test_import_size_option(net):
    """Max. import size: 1–2048 MB, default 100 MB; used in bytes by the manager."""
    for value in (0, 2049, "100"):
        with pytest.raises(ValueError):
            app_options.merge(OPTIONS, {"import_max_mb": value})
    new, changed = app_options.merge(OPTIONS, {"import_max_mb": 2048})
    assert changed == ["import_max_mb"] and new["import_max_mb"] == 2048
    assert app_options.DEFAULTS["import_max_mb"] == 100
    assert make_manager(net, import_max_mb=5).import_max == 5 * 1048576
    assert make_manager(net).import_max == 100 * 1048576


def test_removed_options_never_propagate():
    """Legacy keys (shared password, hourly interval, old log limit) are dropped."""
    legacy = {**OPTIONS, "shelly_password": "secret!", "check_interval_hours": 24, "log_max_entries": 20000}
    view = app_options.public_view(legacy)
    assert "shelly_password" not in view and "check_interval_hours" not in view and "log_max_entries" not in view
    assert "secret!" not in json.dumps(view)
    new, _ = app_options.merge(legacy, {"check_time": "03:00"})
    assert "shelly_password" not in new


def test_resolve_host_names_is_off_by_default():
    """resolve_host_names: default off, only true/false accepted."""
    assert app_options.public_view(OPTIONS)["resolve_host_names"] is False
    with pytest.raises(ValueError):
        app_options.merge(OPTIONS, {"resolve_host_names": "yes"})
    new, changed = app_options.merge(OPTIONS, {"resolve_host_names": True})
    assert new["resolve_host_names"] is True and changed == ["resolve_host_names"]


def test_keep_installed_and_offer_after_days():
    """keep_installed: default on; offer_after_days: 0–60 days, default 0 (offer at once)."""
    base = {k: v for k, v in OPTIONS.items() if k not in ("keep_installed", "offer_after_days")}
    view = app_options.public_view(base)
    assert view["keep_installed"] is True and view["offer_after_days"] == 0
    for bad in (-1, 61, "7", True):
        with pytest.raises(ValueError):
            app_options.merge(base, {"offer_after_days": bad})
    new, changed = app_options.merge(base, {"offer_after_days": 60, "keep_installed": False})
    assert (new["offer_after_days"], new["keep_installed"]) == (60, False)
    assert changed == ["keep_installed", "offer_after_days"]



async def test_base_color_choice(net):
    """base_color: "default" by default, only the listed values (also over HTTP and in a
    stored set); the page carries the saved value on its root element, an invalid one the default."""
    assert app_options.public_view(OPTIONS)["base_color"] == "default"
    for bad in ("red", "Teal", "#00897b", "", None, 1, True, ["teal"]):
        with pytest.raises(ValueError):
            app_options.merge(OPTIONS, {"base_color": bad})
    new, changed = app_options.merge(OPTIONS, {"base_color": "teal"})
    assert new["base_color"] == "teal" and changed == ["base_color"]
    assert app_options.change_list(app_options.with_defaults(OPTIONS), new, changed) == [
        {"option": "base_color", "old": "default", "new": "teal"}]
    options, dropped = app_options.take_over({"base_color": "<b>"})
    assert dropped == ["base_color"] and options["base_color"] == "default"
    for stored, shown in (("violet", "violet"), ('"><script>', "default"), (None, "default")):
        client = await web_client(make_manager(net, base_color=stored))
        try:
            page = await (await client.get("/")).text()
            assert f'<html lang="en" data-base-color="{shown}">' in page and "__BASE_COLOR__" not in page
            if stored == "violet":
                r = await client.post("/api/settings", json={"base_color": "red"}, headers={"X-CSRF-Token": client.csrf})
                assert r.status == 400 and "base_color: one of default, blue" in await r.text()
                assert (await (await client.get("/api/settings")).json())["base_color"] == "violet"
        finally:
            await client.close()

async def test_base_color_alone_saves_without_a_restart(net, monkeypatch):
    """A save that changes only options of NO_RESTART (the base colour) stores them, logs the
    change and keeps the app running, also while work runs; any other changed key restarts."""
    import web_settings
    assert not app_options.needs_restart([]) and not app_options.needs_restart(["base_color"])
    assert app_options.needs_restart(["host_port"]) and app_options.needs_restart(["base_color", "log_entry_limit"])
    monkeypatch.setattr(web_settings, "RESTART_DELAY_S", 0)
    m = make_manager(net)
    restarts = []

    async def restart_app():
        restarts.append(True)

    m.restart_app = restart_app
    client = await web_client(m)
    try:
        hdr = {"X-CSRF-Token": client.csrf}
        m.settings_warning = app_options.SETTINGS_INVALID   # cleared by a successful save
        m.schedule_running = "Night"   # running work blocks only a save with a restart
        r = await client.post("/api/settings", json={"base_color": "teal"}, headers=hdr)
        assert r.status == 200 and await r.json() == {"changed": ["base_color"], "restarting": False}
        await asyncio.sleep(0.05)
        assert restarts == [] and m.options["base_color"] == "teal" and m.settings_warning is None
        assert json.loads(data_paths.SETTINGS_FILE.read_text())["base_color"] == "teal"
        assert '<html lang="en" data-base-color="teal">' in await (await client.get("/")).text()
        entry = [e for e in m.events.entries if e["kind"] == "options"][-1]
        assert entry["changes"] == [{"option": "base_color", "old": "default", "new": "teal"}]
        r = await client.post("/api/settings", json={"base_color": "green", "log_entry_limit": 500}, headers=hdr)
        assert r.status != 200 and "Not possible" in await r.text() and m.options["base_color"] == "teal"
        m.schedule_running = None
        r = await client.post("/api/settings", json={"base_color": "green", "log_entry_limit": 500}, headers=hdr)
        assert (await r.json())["restarting"] is True
        await asyncio.sleep(0.05)
        assert restarts == [True]
    finally:
        await client.close()


def test_allow_downgrade_is_an_optional_switch():
    """allow_downgrade: no default (missing = off), only true/false accepted."""
    without = {k: v for k, v in OPTIONS.items() if k != "allow_downgrade"}
    assert "allow_downgrade" not in app_options.public_view(without)
    with pytest.raises(ValueError):
        app_options.merge(without, {"allow_downgrade": "yes"})
    new, changed = app_options.merge(without, {"allow_downgrade": True})
    assert new["allow_downgrade"] is True and changed == ["allow_downgrade"]


async def test_missing_url_blocks_installations(net):
    m = manager.Manager(without_url(), session=None, token="t")
    assert m.download_base is None and m.download_base_issue == "missing"
    m.devices[A] = {"status": manager_core.STATUS_READY, "sha256": "a" * 64, "gen": 2}
    assert await m.install(A, "a" * 64, "u") is False
    state = m.public_state()["download_base"]
    assert state["issue"] == "missing" and "Settings tab" in state["message"]


FORMER_EXAMPLE = "http://192.168.178.50:8098"  # example address of early release candidates


async def test_former_example_address_is_an_ordinary_lan_address(net):
    """The former example address needs no confirmation: no issue, no notice, no confirm route."""
    for url in (FORMER_EXAMPLE, FORMER_EXAMPLE + "/"):
        m = make_manager(net, download_base_url=url)
        assert m.download_base_issue is None
        assert m.public_state()["download_base"] == {"url": FORMER_EXAMPLE, "issue": None, "message": None}
    client = await web_client(m)
    try:
        r = await client.post("/api/settings/download-base/confirm", json={"url": FORMER_EXAMPLE},
                              headers={"X-CSRF-Token": client.csrf})
        assert r.status == 404  # the route no longer exists
    finally:
        await client.close()


async def test_stored_confirmation_of_older_versions_is_dropped(net):
    """A confirmation stored by an earlier version is ignored on read and dropped on save."""
    data_paths.STATE_FILE.write_text(json.dumps({"first_start_open": False, "download_base_confirmed": FORMER_EXAMPLE}))
    m = make_manager(net, download_base_url=FORMER_EXAMPLE)
    m.save()
    assert "download_base_confirmed" not in json.loads(data_paths.STATE_FILE.read_text())
    assert not hasattr(m, "download_base_confirmed")


async def test_stored_public_ip_blocks_installations_until_corrected(net):
    """An address saved before the rule existed: installations stay disabled, the notice names why."""
    m = make_manager(net, download_base_url="http://203.0.113.10:8098")
    assert m.download_base_issue == "not_private"
    state = m.public_state()["download_base"]
    assert state["issue"] == "not_private" and "private network" in state["message"]
    m.devices[A] = {"status": manager_core.STATUS_READY, "sha256": "a" * 64, "gen": 2}
    assert await m.install(A, "a" * 64, "u") is False
    assert make_manager(net, download_base_url="http://[fd00::2]:8098").download_base_issue is None


@pytest.mark.parametrize("url", [
    "http://user:pw@192.168.1.5:8098",
    "http://user@192.168.1.5:8098",
    "http://192.168.1.5:8098/?x=1",
    "http://192.168.1.5:8098/#top",
    "ftp://192.168.1.5:8098",
    "http://192.168.1.5:99999",
    "http://192.168.1.5:80a",
    "http://192.168.1.5:8098/" + "a" * 200,
    "http://192.168.1.5:8098?",
    "http://192.168.1.5:8098#",
    "http://192.168.1.5:8098/?",
    "http://192.168.1.5:8098/a#",
    "http://192.168.1.5:",
    "http://192.168.1.5:0",
    "http://[fd00::2]:",
    "http://:pw@192.168.1.5:8098",
])
async def test_stored_url_is_checked_with_the_whole_rule(net, url):
    """Options: a stored download base URL (older version, settings file changed by hand)
    breaking any part of the rule of a save – scheme, port (1 to 65535, not empty), user name
    or password, "?" or "#" (also an empty query or fragment), length – blocks installations
    with the notice "invalid", as a save refuses it."""
    m = make_manager(net, download_base_url=url)
    assert m.download_base_issue == "invalid"
    assert m.public_state()["download_base"]["message"] == manager_core.DOWNLOAD_BASE_MESSAGES["invalid"]
    with pytest.raises(ValueError, match="download_base_url"):
        app_options.merge(OPTIONS, {"download_base_url": url})


async def test_stored_url_with_credentials_is_shown_without_them(net, monkeypatch, caplog):
    """Options: a stored download base URL with user name and password (only possible by
    editing the settings file) is refused, and the state, the Settings tab, the start log line
    (download_base_shown) and the log entry of its replacement show it without them; the host
    port check does not use the refused address."""
    url = "http://admin:s3cret@192.168.1.5:8098"
    m = make_manager(net, download_base_url=url)
    assert m.download_base_issue == "invalid" and m.download_base == url  # stored value unchanged
    shown = "http://***@192.168.1.5:8098"
    assert m.download_base_shown == shown and m.public_state()["download_base"]["url"] == shown
    assert m.options_view()["download_base_url"] == shown
    assert "s3cret" not in json.dumps(m.public_state()) and "admin" not in json.dumps(m.options_view())
    assert app_options.shown_base_url("http://u:p/w@ha.lan:8098") == "http://***@ha.lan:8098"  # "/" in the password
    assert app_options.shown_base_url("u:p@ha.lan") == "***@ha.lan"  # no scheme
    assert app_options.shown_base_url("http://ha.lan:8098/a@b") == "http://ha.lan:8098/a@b"  # valid: as stored
    asked = []

    async def port_open(host, port):
        asked.append((host, port))
        raise ConnectionRefusedError

    monkeypatch.setattr(manager_core, "port_open", port_open)
    with caplog.at_level("WARNING"):
        await m._check_port_free(8100, url)
    assert asked == [] and "no valid download base URL" in caplog.text
    await m.save_options({"download_base_url": "http://192.168.1.6:8098"}, user="Admin")
    entry = [e for e in m.events.entries if e["kind"] == "options"][-1]
    assert {"option": "download_base_url", "old": shown, "new": "http://192.168.1.6:8098"} in entry["changes"]
    assert "s3cret" not in json.dumps(m.events.entries)


@pytest.mark.parametrize("url", ["http://homeassistant.local:8098", "https://192.168.1.5:8443/fw"])
async def test_stored_host_name_stays_allowed(net, url):
    """Options: a host name (not checkable, discouraged in the Settings tab) and an address
    with a path still pass the rule, stored and on save."""
    assert make_manager(net, download_base_url=url).download_base_issue is None
    assert app_options.download_base_problem(url) is None


async def test_changing_the_url_drops_the_connection_test(net):
    """A new address drops the result of the last connection test and the recorded
    complete downloads (per device and the newest one)."""
    m = make_manager(net)
    m.connection_test = {"ok": False, "url": OPTIONS["download_base_url"], "at": 1, "device": "Hall", "error": "timeout"}
    m.devices[A] = {"name": "Kitchen", "served_ok": {"at": 5, "url": OPTIONS["download_base_url"]}}
    m.last_download = {"at": 5, "url": OPTIONS["download_base_url"], "device": "Kitchen"}
    assert await m.save_options({"download_base_url": "http://192.168.1.5:8098"}) == ["download_base_url"]
    assert m.connection_test is None and m.last_download is None and "served_ok" not in m.devices[A]
    stored = json.loads(data_paths.STATE_FILE.read_text())
    assert stored["connection_test"] is None and stored["last_download"] is None


def test_empty_url_unsets_the_option():
    new, changed = app_options.merge({**OPTIONS}, {"download_base_url": ""})
    assert changed == ["download_base_url"] and "download_base_url" not in new
    new, changed = app_options.merge(without_url(), {"download_base_url": ""})
    assert changed == [] and "download_base_url" not in new
    with pytest.raises(ValueError):
        app_options.merge(OPTIONS, {"check_time": ""})  # only optional options can be emptied


async def test_web_install_refused_while_the_url_is_missing(net):
    """Without a download base URL the install route answers 409 with the notice text."""
    m = manager.Manager(without_url(), session=None, token="t")
    m.first_start_open = False
    m.devices[A] = {"status": manager_core.STATUS_READY, "sha256": "a" * 64, "gen": 2, "name": "K"}
    client = await web_client(m)
    try:
        hdr = {"X-CSRF-Token": client.csrf}
        r = await client.post(f"/api/devices/{A}/install", json={"sha256": "a" * 64, "confirm": True}, headers=hdr)
        assert r.status == 409 and await r.text() == manager_core.DOWNLOAD_BASE_MESSAGES["missing"]
    finally:
        await client.close()


class _InfoResponse:
    """Answer of the fake Supervisor to GET /addons/self/info."""

    def __init__(self, body, status=200):
        self.body, self.status = body, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientError(f"status {self.status}")

    async def json(self, content_type=None):
        return self.body


class _InfoSession:
    """Session that only answers GET /addons/self/info (counts the requests)."""

    def __init__(self, *answers):
        self.answers, self.urls = list(answers), []

    def get(self, url, **_kwargs):
        self.urls.append(url)
        return self.answers.pop(0)


async def test_app_page_link(net):
    """Changelog link: the app page from the Supervisor slug, read once; the list of
    apps while the slug is not available (error or invalid slug), then asked again."""
    m = make_manager(net)
    m.session = _InfoSession(_InfoResponse({}, status=403), _InfoResponse({"data": {"slug": "../x"}}),
                             _InfoResponse({"result": "ok", "data": {"slug": "a0d7b954_shelly_firmware_manager"}}))
    assert await m.app_page() == "/config/apps"
    assert await m.app_page() == "/config/apps"
    assert await m.app_page() == "/config/app/a0d7b954_shelly_firmware_manager/info"
    assert await m.app_page() == "/config/app/a0d7b954_shelly_firmware_manager/info"
    assert m.session.urls == ["http://supervisor/addons/self/info"] * 3
    client = await web_client(m)
    try:
        r = await client.get("/api/settings/app-page")
        assert (await r.json()) == {"url": "/config/app/a0d7b954_shelly_firmware_manager/info"}
    finally:
        await client.close()


def test_app_configuration_holds_only_the_hint():
    """Configuration tab of the app page: only the hint field "settings" (no effect),
    named in every language of translations/; every option lives in the Settings tab, and
    every option without a default there is an optional switch or the optional download base URL."""
    config = (APP_DIR / "config.yaml").read_text()
    assert config.endswith('\noptions:\n  settings: ""\nschema:\n  settings: "str?"\n')
    langs = sorted(p.stem for p in (APP_DIR / "translations").glob("*.yaml"))
    assert {"en", "de", "nl", "fr", "it", "es", "pl", "pt"} <= set(langs)
    for lang in langs:
        text = (APP_DIR / "translations" / f"{lang}.yaml").read_text()
        block = text[text.index("\nconfiguration:\n"):text.index("\nnetwork:")]
        assert re.findall(r"^  (\w+):", block, re.M) == ["settings"] and "    name: " in block and "    description: " in block
    js = (ROOT / "ui-src" / "js" / "app-settings.js").read_text()
    fields = re.findall(r'^  \["(\w+)", "([^"]+)", "\w+", "([^"]*)", ', js, re.M)
    # host_port: not stored by the app, set in Home Assistant (Manager.save_options)
    assert {f[0] for f in fields} == app_options.KEYS | {"host_port"}
    assert app_options.KEYS - set(app_options.DEFAULTS) == {"download_base_url", "allow_downgrade", "beta_firmware"}
    assert "settings" not in app_options.with_defaults({"settings": "typed"})


def test_take_over_keeps_valid_values_only():
    """Options kept by the Supervisor: valid values stay, invalid ones fall back to the
    default (and are named), unknown keys are dropped."""
    options, dropped = app_options.take_over({"backup_keep": 99, "resolve_host_names": True, "old_key": 1,
                                              "pinned_certificates": [{"host": "evil.example", "sha256": "00"}],
                                              "download_base_url": 5})
    assert dropped == ["backup_keep", "download_base_url", "pinned_certificates"]
    assert options == {**app_options.DEFAULTS, "resolve_host_names": True}


async def test_sensor_options_are_off_and_apply_without_a_restart(net, monkeypatch):
    """ha_sensors and ha_sensor_details: switches, off by default (also for a stored set
    without them), like ha_install_event, shown by GET /api/settings and saved by POST /api/settings without a
    restart, also while work runs; anything but a bool is refused."""
    import web_settings
    assert {"ha_sensors", "ha_sensor_details", "ha_install_event"} <= set(app_options.BOOLS) & app_options.NO_RESTART
    assert app_options.with_defaults(dict(OPTIONS))["ha_sensors"] is False
    assert app_options.with_defaults(dict(OPTIONS))["ha_sensor_details"] is False
    assert app_options.with_defaults(dict(OPTIONS))["ha_install_event"] is False
    assert not app_options.needs_restart(["ha_sensors", "ha_sensor_details", "ha_install_event"])
    with pytest.raises(ValueError):
        app_options.merge(app_options.with_defaults(dict(OPTIONS)), {"ha_sensors": "yes"})
    monkeypatch.setattr(web_settings, "RESTART_DELAY_S", 0)
    m = make_manager(net)
    restarts = []

    async def restart_app():
        restarts.append(True)

    m.restart_app = restart_app
    client = await web_client(m)
    try:
        hdr = {"X-CSRF-Token": client.csrf}
        shown = await (await client.get("/api/settings")).json()
        assert shown["ha_sensors"] is False and shown["ha_sensor_details"] is False and shown["ha_install_event"] is False
        m.installing.add(A)  # running work blocks only a save with a restart
        r = await client.post("/api/settings", json={"ha_sensors": True, "ha_sensor_details": True, "ha_install_event": True},
                              headers=hdr)
        assert r.status == 200 and (await r.json())["restarting"] is False
        await asyncio.sleep(0.05)
        assert restarts == [] and m.options["ha_sensors"] is True and m.sensors_changed.is_set()
        stored = json.loads(data_paths.SETTINGS_FILE.read_text())
        assert stored["ha_sensors"] is True and stored["ha_sensor_details"] is True and stored["ha_install_event"] is True
    finally:
        m.installing.discard(A)
        await client.close()


@pytest.mark.parametrize(("stored", "changes", "deletes"), [
    ({"backup_keys_store": True}, {"backup_keys_store": False}, True),
    ({}, {"backup_keys_store": False}, False),  # nothing is stored
    ({"default_config_manage": True, "default_config_passwords_store": True}, {"default_config_manage": False}, True),
    ({"default_config_manage": True, "default_config_passwords_store": True},
     {"default_config_passwords_store": False}, True),
    ({"default_config_manage": True}, {"default_config_manage": False}, False),
    ({"backup_keys_store": True}, {"backup_keys_store": True, "backup_keep": 5}, False),
])
def test_saves_that_delete_stored_secrets(stored, changes, deletes):
    """Only switching off an option whose keys or passwords are stored deletes them."""
    assert app_options.deletes_secrets({**OPTIONS, **stored}, changes) is deletes


async def test_switching_off_stored_secrets_needs_the_confirmation(net):
    """POST /api/settings: a save that deletes stored keys or passwords without "confirm": true
    is refused with 400 and changes nothing; with it (never stored itself) it applies. Other
    saves need none."""
    m = make_manager(net, backup_keys_store=True, default_config_manage=True, default_config_passwords_store=True)
    client = await web_client(m)
    try:
        hdr = {"X-CSRF-Token": client.csrf}
        for body in ({"backup_keys_store": False}, {"default_config_manage": False},
                     {"default_config_passwords_store": False, "confirm": "yes"}):
            answer = await client.post("/api/settings", json=body, headers=hdr)
            assert answer.status == 400 and "Confirmation incomplete" in await answer.text()
        assert m.options["backup_keys_store"] is True and m.options["default_config_manage"] is True
        body = {"backup_keys_store": False, "default_config_passwords_store": False, "confirm": True}
        answer = await client.post("/api/settings", json=body, headers=hdr)
        assert answer.status == 200
        assert (await answer.json())["changed"] == ["backup_keys_store", "default_config_passwords_store"]
        assert m.options["backup_keys_store"] is False and "confirm" not in m.options
        assert "confirm" not in json.loads(data_paths.SETTINGS_FILE.read_text())
        assert (await client.post("/api/settings", json={"base_color": "teal"}, headers=hdr)).status == 200
    finally:
        await client.close()
