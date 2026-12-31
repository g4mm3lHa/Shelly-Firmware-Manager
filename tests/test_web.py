"""HTTP tests of the UI app: endpoints, CSRF, Ingress, 409s, upload, headers.

All HA/Shelly/vendor traffic is mocked (conftest.FakeNet) or goes to local test servers."""

import asyncio
import datetime
import json
import logging
import re
import time
from types import SimpleNamespace

import data_paths
import manager
import manager_checks
import manager_core
import manager_devices
import manager_installs
import manager_store
import schedule
import shelly
import shelly_cloud
import web_base
import web_ui
from aiohttp.test_utils import TestClient, TestServer
from conftest import A, B, C
from helpers import binary, firmware_zip, store


def hdr(c):
    """Headers of a valid write request."""
    return {"X-CSRF-Token": c.csrf}


async def wait_idle(mgr):
    """Wait until background checks finished."""
    for _ in range(200):
        if not mgr.checking and not mgr.device_checks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("check did not finish")


async def test_check_device_endpoint(client, mgr, net):
    """POST /api/devices/{id}/check starts only this device; state shows it afterwards."""
    await mgr.scan()
    last = mgr.last_scan
    r = await client.post(f"/api/devices/{A}/check", json={}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["started"]
    await wait_idle(mgr)
    state = await (await client.get("/api/state")).json()
    assert state["last_scan"] == last and state["progress"] is None
    dev = next(d for d in state["devices"] if d["id"] == A)
    assert dev["activity"] is None and dev["last_success"]


async def test_double_tap_gets_409(client, mgr, net):
    """Two quick requests for one device: the second is refused synchronously (no
    double check), as is the full check; another device is checked in parallel."""
    await mgr.scan()
    net.gate = asyncio.Event()
    r1 = await client.post(f"/api/devices/{A}/check", json={}, headers=hdr(client))
    r2 = await client.post(f"/api/devices/{A}/check", json={}, headers=hdr(client))
    r3 = await client.post("/api/scan", json={}, headers=hdr(client))
    r4 = await client.post(f"/api/devices/{B}/check", json={}, headers=hdr(client))
    assert (r1.status, r2.status, r3.status, r4.status) == (200, 409, 409, 200)  # B: in parallel
    state = await (await client.get("/api/state")).json()
    assert not state["scanning"] and state["progress"] is None
    assert state["busy"] == "Checking 2 devices" and "busy_note" not in state
    net.gate.set()
    await wait_idle(mgr)
    checks = [e for e in mgr.events.entries if e["kind"] == "check" and e.get("trigger") == "device"]
    assert len(checks) == 2
    # newest log entry for the Logs tab (reload, unread mark); no schedule running
    state = await (await client.get("/api/state")).json()
    assert state["log_latest"] == mgr.events.latest() > 0 and state["schedule_running"] is None


async def test_double_scan_gets_409(client, mgr, net):
    """'Check now' twice: one check only."""
    net.gate = asyncio.Event()
    r1 = await client.post("/api/scan", json={}, headers=hdr(client))
    r2 = await client.post("/api/scan", json={}, headers=hdr(client))
    assert (r1.status, r2.status) == (200, 409)
    net.gate.set()
    await wait_idle(mgr)
    assert len([e for e in mgr.events.entries if e["kind"] == "check"]) == 1


async def test_check_endpoint_requires_csrf_json_and_known_id(client, mgr):
    """CSRF, JSON content type and device ID validation apply to the new endpoint."""
    await mgr.scan()
    assert (await client.post(f"/api/devices/{A}/check", json={})).status == 403
    r = await client.post(f"/api/devices/{A}/check", data="x", headers={**hdr(client), "Content-Type": "text/plain"})
    assert r.status == 415
    assert (await client.post("/api/devices/" + "f" * 32 + "/check", json={}, headers=hdr(client))).status == 404
    assert (await client.post("/api/devices/../check", json={}, headers=hdr(client))).status in (404, 400)
    assert not mgr.checking


async def test_non_ingress_refused(mgr):
    """Requests not coming from the Ingress proxy are refused."""
    app = web_ui.build_ui_app(mgr)  # default: 172.30.32.2
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/api/state")).status == 403
        assert (await c.post(f"/api/devices/{A}/check", json={})).status == 403


async def test_security_headers_on_new_endpoint(client, mgr):
    """Security headers also on the new endpoint and on errors."""
    await mgr.scan()
    r = await client.post(f"/api/devices/{A}/check", json={}, headers=hdr(client))
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    await wait_idle(mgr)
    r = await client.post("/api/devices/" + "f" * 32 + "/check", json={}, headers=hdr(client))
    assert "Content-Security-Policy" in r.headers


async def test_shutdown_cancels_running_check(mgr, net):
    """App stop during a check: the task is cancelled and nothing stays 'checking'."""
    app = web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1")
    c = TestClient(TestServer(app))
    await c.start_server()
    page = await (await c.get("/")).text()
    token = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
    net.gate = asyncio.Event()
    assert (await c.post("/api/scan", json={}, headers={"X-CSRF-Token": token})).status == 200
    await asyncio.sleep(0.05)
    assert mgr.activity
    await c.close()  # runs on_shutdown -> cancel_background
    assert mgr.activity == {} and mgr.progress is None and not mgr.checking


async def test_beta_mark_only_in_pre_releases(mgr):
    """The red "(beta)" next to the title: shown for an RC, never for a final version
    (an empty version, e.g. tests and demos, counts as final)."""

    async def page(version):
        async with TestClient(TestServer(web_ui.build_ui_app(mgr, ingress_ip="127.0.0.1", app_version=version))) as c:
            return await (await c.get("/")).text()

    assert web_ui.BETA_MARK in await page("3.8.0-rc1")
    for final in ("3.8.0", "10.0.0", ""):
        html = await page(final)
        assert "(beta)" not in html and "__BETA__" not in html
    assert not web_ui.is_beta("3.8.0") and web_ui.is_beta("3.8.0-rc2")


async def test_state_etag_304(client, mgr):
    """Unchanged state: 304 without body; changed state: new ETag and full body."""
    await mgr.scan()
    r1 = await client.get("/api/state")
    tag = r1.headers["ETag"]
    assert r1.status == 200 and len(await r1.read()) > 100
    r2 = await client.get("/api/state", headers={"If-None-Match": tag})
    assert r2.status == 304 and await r2.read() == b"" and r2.headers["ETag"] == tag
    assert r2.headers["Cache-Control"] == "no-store"
    mgr.devices[A]["name"] = "Renamed"
    r3 = await client.get("/api/state", headers={"If-None-Match": tag})
    assert r3.status == 200 and r3.headers["ETag"] != tag


async def test_state_etag_ignores_running_step_seconds(client, mgr, monkeypatch):
    """During an installation step only the running seconds grow: same ETag (304), while the
    body still carries them; a new sign of life of the step (seconds from 0 again) and the
    turn to "late" change the ETag."""
    await mgr.scan()
    mgr._set_step(A, "verify", give_up=90)
    r1 = await client.get("/api/state")
    tag, step = r1.headers["ETag"], next(d for d in (await r1.json())["devices"] if d["id"] == A)["install_step"]
    assert step["step"] == "verify" and step["seconds"] == 0
    start = mgr.install_steps[A]["quiet"]
    monkeypatch.setattr(manager_installs, "time", SimpleNamespace(monotonic=lambda: start + 5.5, time=time.time))
    assert (await client.get("/api/state", headers={"If-None-Match": tag})).status == 304
    body = await (await client.get("/api/state")).json()
    assert next(d for d in body["devices"] if d["id"] == A)["install_step"]["seconds"] == 5
    mgr.install_steps[A]["quiet"] = start + 3   # an answer: the seconds start again
    assert (await client.get("/api/state", headers={"If-None-Match": tag})).status == 200
    mgr.install_steps[A]["quiet"] = start
    monkeypatch.setattr(manager_installs, "time", SimpleNamespace(monotonic=lambda: start + 35.5, time=time.time))
    assert (await client.get("/api/state", headers={"If-None-Match": tag})).status == 200   # late: the pill turns yellow


async def test_state_etag_stays_while_a_check_is_due(client, mgr, monkeypatch):
    """A due automatic check names its due time as the next run: polls seconds apart get the same ETag (304).
    The clock of the state is fixed: it starts at the due time itself."""
    await mgr.scan()
    mgr.schedule = {"days": 7, "time": "02:45", "anchor": "2020-01-01", "last_date": None}
    due = schedule.instant(datetime.date(2020, 1, 8), "02:45", mgr.tz)
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: due))
    r1 = await client.get("/api/state")
    tag, nxt = r1.headers["ETag"], (await r1.json())["schedule"]["next"]
    assert nxt == due
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: due + 5))
    assert (await client.get("/api/state", headers={"If-None-Match": tag})).status == 304


async def test_static_cache_only_for_current_version(client):
    """Versioned static URL -> long browser cache; without/old version -> no-store; page itself no-store."""
    page = await client.get("/")
    html = await page.text()
    assert page.headers["Cache-Control"] == "no-store"
    version = re.search(r'static/start\.js\?v=([0-9a-f]{16})"', html).group(1)
    assert f"static/style.css?v={version}" in html and "__ASSET_VERSION__" not in html
    r = await client.get(f"/static/app.js?v={version}")
    assert r.status == 200 and r.headers["Cache-Control"] == web_ui.STATIC_CACHE
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    assert (await client.get("/static/app.js")).headers["Cache-Control"] == "no-store"
    assert (await client.get("/static/app.js?v=0000000000000000")).headers["Cache-Control"] == "no-store"
    assert (await client.get(f"/static/nope.js?v={version}")).status == 404


async def test_ignore_and_reload_endpoints(client, mgr, net):
    """3.0: /ignore and /reload with CSRF, JSON, ID and type checks."""
    await mgr.scan()
    for path, body in (("ignore", {"ignored": True}), ("reload", {})):
        assert (await client.post(f"/api/devices/{A}/{path}", json=body)).status == 403
        r = await client.post(f"/api/devices/{A}/{path}", data="x", headers={**hdr(client), "Content-Type": "text/plain"})
        assert r.status == 415
        assert (await client.post("/api/devices/" + "f" * 32 + f"/{path}", json=body, headers=hdr(client))).status == 404
    assert (await client.post(f"/api/devices/{A}/ignore", json={"ignored": "yes"}, headers=hdr(client))).status == 400
    r = await client.post(f"/api/devices/{A}/ignore", json={"ignored": True}, headers=hdr(client))
    assert r.status == 200 and (await r.json()) == {"ignored": True}
    offers = net.offer_calls
    r = await client.post(f"/api/devices/{B}/reload", json={}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["warning"] is None and net.offer_calls == offers


async def test_remove_from_list_endpoint(client, mgr, net):
    """/forget: only removed devices, only with confirmation (CSRF and JSON rules);
    the state names the section and the reachability of the removed device."""
    await mgr.scan()
    url = f"/api/devices/{C}/forget"
    assert (await client.post(url, json={"confirm": True})).status == 403
    assert (await client.post(url, json={"confirm": True}, headers=hdr(client))).status == 400  # not removed
    net.removed.add(C)
    await mgr.scan()
    state = await (await client.get("/api/state")).json()
    row = next(d for d in state["devices"] if d["id"] == C)
    assert row["section"] == "removed" and row["removed"] and row["removed_reachable"] is True
    assert next(d for d in state["devices"] if d["id"] == A)["section"] == "updates" and state["others"] == []
    assert (await client.post(url, json={}, headers=hdr(client))).status == 400
    r = await client.post(url, json={"confirm": True}, headers=hdr(client))
    assert r.status == 200 and C not in mgr.devices
    assert (await client.post(url, json={"confirm": True}, headers=hdr(client))).status == 404


async def test_unknown_file_can_be_deleted_but_not_downloaded(client, mgr, net):
    """An unknown file of the firmware folder is listed and deletable over HTTP; other
    firmware routes do not serve it."""
    name = "e" * 64 + ".zip"
    (data_paths.FW_DIR / name).write_bytes(b"x" * 100)
    mgr.cleanup_firmware()
    listed = (await (await client.get("/api/firmware")).json())["firmware"]
    assert {"name": name, "unknown": True, "size": 100, "deletable": True, "locked": None} in listed
    assert (await client.get(f"/api/firmware/{name}/download")).status == 404
    url = f"/api/firmware/{name}/delete"
    r = await client.post(url, json={"confirm": True, "acknowledged": True}, headers=hdr(client))
    assert r.status == 200 and not (data_paths.FW_DIR / name).exists()
    assert (await client.post(url, json={"confirm": True, "acknowledged": True}, headers=hdr(client))).status == 404


async def test_password_endpoint_validation(client, mgr, net):
    """Unknown mode and missing confirmation are refused; no secret is echoed."""
    await mgr.scan()
    url = f"/api/devices/{A}/password"
    r = await client.post(url, json={"mode": "bogus", "password": "x", "confirm": True}, headers=hdr(client))
    assert r.status == 400
    r = await client.post(url, json={"mode": "enable", "password": "Secret-9", "confirm": False}, headers=hdr(client))
    assert r.status == 400 and "Secret-9" not in await r.text()
    r = await client.post(url, json={"mode": "forget", "confirm": True}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["password_set"] is False
    r = await client.post(url, json={"mode": "enable", "password": "Secret-9", "confirm": True, "acknowledged": True,
                          "keep": "no"}, headers=hdr(client))
    assert r.status == 400 and "Secret-9" not in await r.text()
    mgr.devices[A]["gen"] = 1  # a Gen1 Shelly takes at most 50 characters
    long = "Secret-" + "9" * 44
    r = await client.post(url, json={"mode": "enable", "password": long, "confirm": True, "acknowledged": True},
                          headers=hdr(client))
    assert r.status == 400 and long not in await r.text()
    for name, text in ((5, "Invalid password request"), ("a:b", "user name must have")):
        r = await client.post(url, json={"mode": "enable", "password": "Secret-9", "confirm": True,
                                         "acknowledged": True, "username": name}, headers=hdr(client))
        assert r.status == 400 and text in await r.text() and "Secret-9" not in await r.text()


async def test_storage_errors_name_no_path(client, mgr, monkeypatch, caplog):
    """API: a file system error while an upload, a store import or a backup import is stored
    (e.g. a full disk) answers 409 with the reason only (web_base.STORAGE_FAILED), never a
    path below /data; the log keeps the whole error."""
    error = OSError(28, "No space left on device", "/data/firmware/.part-0123")

    def failing(*_args, **_kwargs):
        raise error

    async def failing_async(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(mgr, "confirm_upload", failing)
    monkeypatch.setattr(mgr, "confirm_import", failing_async)
    monkeypatch.setattr(mgr, "confirm_backup_store_import", failing_async)
    calls = (
        ("/api/firmware/upload/confirm", {"token": "t", "type": "Plus1", "version": "1.3.0"}),
        ("/api/firmware/import/confirm", {"token": "t", "acknowledged": True}),
        ("/api/backups/store/import/confirm", {"token": "t", "acknowledged": True}),
    )
    with caplog.at_level(logging.ERROR):
        for url, body in calls:
            r = await client.post(url, json=body, headers=hdr(client))
            text = await r.text()
            assert r.status == 409 and text == web_base.STORAGE_FAILED.format(error="No space left on device"), url
    assert caplog.text.count("/data/firmware/.part-0123") == 3


async def test_http_upload_flow(client, mgr, net):
    await mgr.scan()
    data = firmware_zip({"name": "Plus1", "version": "1.3.0"}, size=60000)  # larger than 32 KB
    r = await client.post("/api/firmware/upload", data=data, headers=binary(client))
    assert r.status == 200, await r.text()
    staged = await r.json()
    assert staged["detected"]["version"] == "1.3.0" and "path" not in staged
    r = await client.post("/api/firmware/upload/confirm", json={"token": staged["token"], "type": "Plus1",
                          "version": "1.3.0"}, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 200 and (await r.json())["version"] == "1.3.0"
    listing = await (await client.get("/api/firmware")).json()
    assert listing["total_size"] == mgr.store_size() and len(listing["firmware"]) == 2
    # Free disk space of the store volume (Firmware tab summary)
    assert isinstance(listing["free_space"], int) and listing["free_space"] > 0
    # Devices a file is provided for, with their IDs (Install button of the Firmware tab)
    provided = next(f for f in listing["firmware"] if f["version"] == "1.5.0")
    assert {d["id"] for d in provided["devices"]} == {A, C} and all(d["name"] for d in provided["devices"])
    state = await (await client.get("/api/state")).json()
    assert next(d for d in state["devices"] if d["id"] == A)["offer_source"] == "manufacturer"
    # Changelog of a stored firmware for the Firmware tab (flag in the list, text on demand)
    assert provided["changelog"] is False
    r = await client.get(f"/api/firmware/{provided['name']}/changelog")
    assert r.status == 200 and await r.json() == {"available": False, "versions": []}
    mgr.firmware[provided["name"]]["changelog"] = {"date": None, "entries": [{"category": None, "text": "Fix", "models": []}]}
    data = await (await client.get(f"/api/firmware/{provided['name']}/changelog")).json()
    assert data["available"] and data["versions"][0]["version"] == "1.5.0" and data["versions"][0]["entries"][0]["text"] == "Fix"
    assert (await client.get(f"/api/firmware/{'0' * 64}.zip/changelog")).status == 404


async def test_http_upload_guards(client, mgr, net):
    data = firmware_zip()
    r = await client.post("/api/firmware/upload", data=data, headers={**binary(client), "X-CSRF-Token": "x"})
    assert r.status == 403
    r = await client.post("/api/firmware/upload", json={"a": 1}, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 415  # JSON is not accepted here
    # Binary bodies stay refused everywhere else, and JSON keeps its 32 KB limit
    r = await client.post("/api/firmware/upload/confirm", data=data, headers=binary(client))
    assert r.status == 415
    r = await client.post("/api/firmware/upload/confirm", data=json.dumps({"x": "y" * 40000}),
                          headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json"})
    assert r.status == 413
    # Announced size above 64 MiB: refused before the body is read (last – the
    # server closes the connection)
    r = await client.post("/api/firmware/upload", data=data,
                          headers={**binary(client), "Content-Length": str(shelly_cloud.MAX_FW_SIZE + 1)})
    assert r.status == 413


async def test_http_downgrade_refused_while_the_option_is_off(client, mgr, net):
    """allow_downgrade off: the install request is refused with the Settings hint."""
    await mgr.scan()
    _name, sha = store(mgr, "Plus1", "1.4.0")
    mgr.allow_downgrade = False
    r = await client.post(f"/api/devices/{B}/install", json={"sha256": sha, "confirm": True, "downgrade": True,
                          "acknowledged": True}, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 409 and "Allow downgrades" in await r.text()
    assert (await (await client.get("/api/state")).json())["allow_downgrade"] is False


async def test_http_downgrade_and_delete_need_acknowledgment(client, mgr, net):
    await mgr.scan()
    name, sha = store(mgr, "Plus1", "1.4.0")
    r = await client.get(f"/api/devices/{B}/downgrades")
    body = await r.json()
    assert body["installed"] == "1.5.0" and [v["version"] for v in body["versions"]] == ["1.4.0"]
    assert body["blocked"] is None
    hdr = {"X-CSRF-Token": client.csrf}
    r = await client.post(f"/api/devices/{B}/install", json={"sha256": sha, "confirm": True, "downgrade": True},
                          headers=hdr)
    assert r.status == 400
    r = await client.post(f"/api/devices/{B}/install", json={"sha256": "1" * 64, "confirm": True,
                          "downgrade": True, "acknowledged": True}, headers=hdr)
    assert r.status == 409
    r = await client.post(f"/api/firmware/{name}/delete", json={"confirm": True}, headers=hdr)
    assert r.status == 400 and name in mgr.firmware
    r = await client.post(f"/api/firmware/{name}/delete", json={"confirm": True, "acknowledged": True}, headers=hdr)
    assert r.status == 200 and name not in mgr.firmware
    provided = mgr.devices[A]["file"]
    mgr.devices[A]["status"] = "installing"  # a file being installed stays locked
    r = await client.post(f"/api/firmware/{provided}/delete", json={"confirm": True, "acknowledged": True},
                          headers=hdr)
    assert r.status == 409


async def test_http_install_of_a_store_fallback_needs_acknowledgment(client, mgr, net, monkeypatch):
    """A stored version offered while the server could not be asked is installed only
    with the risk acknowledgment."""
    store(mgr, "Plus1", "1.6.0")
    net.offer_error = shelly.ShellyError("408, 'Request Timeout'")
    await mgr.scan()
    started = []

    async def install(device_id, sha, approved_by, downgrade=False, restart_first=False):
        started.append(device_id)
        return True

    monkeypatch.setattr(mgr, "install", install)
    sha, hdr = mgr.devices[A]["sha256"], {"X-CSRF-Token": client.csrf}
    r = await client.post(f"/api/devices/{A}/install", json={"sha256": sha, "confirm": True}, headers=hdr)
    assert r.status == 400 and not started
    r = await client.post(f"/api/devices/{A}/install", json={"sha256": sha, "confirm": True, "acknowledged": True},
                          headers=hdr)
    assert r.status == 200
    await asyncio.sleep(0)
    assert started == [A]


async def test_http_downgrade_refused_while_a_store_fallback_is_offered(client, mgr, net):
    """The rule the row menu shows refuses the downgrade request and names it in the list."""
    store(mgr, "Plus1", "1.6.0")
    _name, older = store(mgr, "Plus1", "1.4.0")
    net.offer_error = shelly.ShellyError("408, 'Request Timeout'")
    await mgr.scan()
    r = await client.get(f"/api/devices/{B}/downgrades")
    assert (await r.json())["blocked"] == manager_store.DOWNGRADE_FALLBACK
    body = {"sha256": older, "confirm": True, "downgrade": True, "acknowledged": True}
    r = await client.post(f"/api/devices/{B}/install", json=body, headers={"X-CSRF-Token": client.csrf})
    assert r.status == 409 and await r.text() == manager_store.DOWNGRADE_FALLBACK


async def test_install_needs_its_confirmation(client, mgr, monkeypatch):
    """An installation starts only with "confirm": true and the SHA-256 of the offered
    update; without either the answer is 400 and nothing starts."""
    await mgr.scan()
    started = []

    async def install(device_id, sha, approved_by, downgrade=False, restart_first=False):
        started.append(device_id)
        return True

    monkeypatch.setattr(mgr, "install", install)
    sha = mgr.devices[A]["sha256"]
    assert sha  # an update is offered: only the missing confirmation refuses it
    for body in ({"sha256": sha}, {"confirm": True}, {"confirm": True, "sha256": "x"}, {"confirm": 1, "sha256": sha}):
        r = await client.post(f"/api/devices/{A}/install", json=body, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete"
    await asyncio.sleep(0.01)
    assert started == [] and not mgr.installing and "planned" not in mgr.devices[A]


async def test_log_entries_can_be_deleted_over_http(client, mgr, net):
    """Delete one entry / all entries – confirmation and CSRF token required."""
    await mgr.scan()
    await mgr.check_device(A)
    entries = (await (await client.get("/api/logs")).json())["entries"]
    target = entries[0]["id"]
    url = f"/api/logs/{target}/delete"
    assert (await client.post(url, json={"confirm": True})).status == 403  # no CSRF token
    r = await client.post(url, json={}, headers=hdr(client))
    assert r.status == 400 and await r.text() == "Confirmation incomplete"
    assert (await client.post("/api/logs/zzz/delete", json={"confirm": True}, headers=hdr(client))).status == 404
    assert (await client.post(f"/api/logs/{'0' * 12}/delete", json={"confirm": True}, headers=hdr(client))).status == 404
    assert (await client.post(url, json={"confirm": True}, headers=hdr(client))).status == 200
    left = (await (await client.get("/api/logs")).json())["entries"]
    assert target not in [e["id"] for e in left] and len(left) == len(entries) - 1
    r = await client.post("/api/logs/clear", json={}, headers=hdr(client))
    assert r.status == 400 and await r.text() == "Confirmation incomplete"
    r = await client.post("/api/logs/clear", json={"confirm": True}, headers={**hdr(client), "X-Remote-User-Name": "alice"})
    assert r.status == 200 and (await r.json())["deleted"] == len(left)
    [entry] = (await (await client.get("/api/logs")).json())["entries"]
    assert entry["kind"] == "log" and entry["user"] == "alice" and entry["entries"] == len(left)


async def test_state_counts_the_stored_older_versions(mgr, net):
    """The row menu disables "Downgrade" without a stored older version."""
    await mgr.scan()
    count = lambda: {d["id"]: d["downgrades"] for d in mgr.public_state()["devices"]}
    assert count() == {A: 0, B: 0, C: 0}  # only 1.5.0 is stored: not older than any device
    store(mgr, "Plus1", "1.3.0")
    store(mgr, "Plus1", "1.4.0")
    store(mgr, "Plus1", "1.4.0", source="upload", content=b"u" * 3000)  # same version: counted once
    store(mgr, "Plus1", "1.2.0-beta1")
    assert count() == {A: 1, B: 2, C: 1}  # A, C on 1.4.0, B on 1.5.0
    assert {i: len(mgr.downgrade_versions(i)) for i in (A, B, C)} == count()


async def test_state_shows_the_downgrade_marker(mgr, net):
    await mgr.scan()
    mgr.devices[B]["downgrade"] = True
    assert next(d for d in mgr.public_state()["devices"] if d["id"] == B)["downgrade"] is True


async def test_link_downloads_answer_get_only(client):
    """Web, downloads through a token (firmware store export, backup export, backup file): a HEAD
    is refused (405) and never reaches the handler that uses one of the token's requests up; their
    status routes answer GET only as well."""
    for path in ("/api/firmware/export/", "/api/backups/store/export/", "/api/backups/download/"):
        assert (await client.head(path + "0" * 32)).status == 405, path
        assert (await client.head(path + "0" * 32 + "/status")).status == 405, path


async def test_http_store_export_and_import(client, mgr, net, monkeypatch):
    """Export (password once, download refused once it was sent – no time after a complete
    transfer here), import in three steps; the password never appears in the state or the log."""
    monkeypatch.setattr(manager_core, "DOWNLOAD_GRACE_S", 0)
    store(mgr, "Plus1", "1.3.0")
    assert (await client.post("/api/firmware/export", json={})).status == 403  # CSRF
    r = await client.post("/api/firmware/export", json={}, headers=hdr(client))
    assert r.status == 200
    prepared = await r.json()
    assert prepared["files"] == 1 and len(prepared["password"]) == 24
    assert (await client.get("/api/firmware/export/zz")).status == 404
    assert (await client.head(f"/api/firmware/export/{prepared['token']}")).status == 405  # token kept
    r = await client.get(f"/api/firmware/export/{prepared['token']}")
    assert r.status == 200 and r.headers["Content-Type"] == "application/zip"
    assert "attachment" in r.headers["Content-Disposition"]
    data = await r.read()
    assert (await client.get(f"/api/firmware/export/{prepared['token']}")).status == 409  # sent: used up
    for name in list(mgr.firmware):
        (data_paths.FW_DIR / name).unlink()
    mgr.firmware.clear()

    r = await client.post("/api/firmware/import", data=data, headers=binary(client, "store.zip"))
    assert r.status == 200, await r.text()
    token = (await r.json())["token"]
    r = await client.post("/api/firmware/import/check", json={"token": token, "password": "wrong"}, headers=hdr(client))
    assert r.status == 400 and "password" in await r.text()
    r = await client.post(
        "/api/firmware/import/check", json={"token": token, "password": prepared["password"]}, headers=hdr(client)
    )
    assert r.status == 200 and len((await r.json())["new"]) == 1
    r = await client.post("/api/firmware/import/confirm", json={"token": token}, headers=hdr(client))
    assert r.status == 400  # without "I created this export myself or I trust its source"
    r = await client.post(
        "/api/firmware/import/confirm", json={"token": token, "acknowledged": True}, headers=hdr(client)
    )
    assert r.status == 200 and (await r.json())["stored"] == 1
    blobs = json.dumps(mgr.public_state()) + json.dumps(mgr.events.list())
    assert prepared["password"] not in blobs


async def test_http_store_import_guards(client, mgr, net):
    """CSRF, the size limit of the option and a missing length are checked before
    anything is stored."""
    r = await client.post("/api/firmware/import", data=b"x" * 10, headers={**binary(client), "X-CSRF-Token": "x"})
    assert r.status == 403
    mgr.import_max = 100
    r = await client.post("/api/firmware/import", data=b"x" * 101, headers=binary(client))
    assert r.status == 413
    r = await client.post("/api/firmware/import", data=b"x" * 50, headers=binary(client))
    assert r.status == 400 and "ZIP" in await r.text()
    r = await client.post("/api/firmware/import", data=b"{}", headers={**hdr(client), "Content-Type": "application/json"})
    assert r.status in (400, 415)
    assert (await client.post("/api/firmware/export", json={}, headers=hdr(client))).status == 409  # empty store


async def test_http_first_start_and_bulk_passwords(client, mgr, net):
    """First-start question: checks refused until Skip. Bulk passwords: validated."""
    mgr.first_start_open = True
    assert (await client.post("/api/scan", json={}, headers=hdr(client))).status == 409
    assert (await client.get("/api/state")).status == 200
    assert (await client.post("/api/first-start/skip", json={}, headers=hdr(client))).status == 200
    assert not mgr.first_start_open
    state = await (await client.get("/api/state")).json()
    assert state["first_start_open"] is False and state["import_max_mb"] == 100
    r = await client.post("/api/devices/passwords", json={"mode": "set", "devices": [A], "password": 5},
                          headers=hdr(client))
    assert r.status == 400
    r = await client.post("/api/devices/passwords", json={"mode": "set", "devices": [A], "password": "pw"},
                          headers=hdr(client))
    assert r.status == 400 and "Confirmation" in await r.text()
    await mgr.scan()
    for name, text in ((["ops"], "Invalid password request"), ("a b", "user name must have")):
        r = await client.post("/api/devices/passwords", json={"mode": "set", "devices": [A], "password": "pw",
                                                              "confirm": True, "acknowledged": True,
                                                              "username": name}, headers=hdr(client))
        assert r.status == 400 and text in await r.text()


async def test_http_upload_and_import_in_parts(client, mgr, net, monkeypatch):
    """Parts with X-Upload-Total/Offset/Transfer (Ingress refuses bodies above 16 MiB);
    invalid headers, oversized parts and totals are refused."""
    import manager_transfer

    monkeypatch.setattr(manager_transfer, "PART_MAX", 20000)
    monkeypatch.setattr(web_base, "PART_MAX", 20000)
    await mgr.scan()
    data = firmware_zip({"name": "Plus1", "version": "1.3.0"}, size=50000)
    transfer, answer = None, None
    for offset in range(0, len(data), 20000):
        part = data[offset : offset + 20000]
        headers = {**binary(client), "X-Upload-Total": str(len(data)), "X-Upload-Offset": str(offset)}
        if transfer:
            headers["X-Upload-Transfer"] = transfer
        r = await client.post("/api/firmware/upload", data=part, headers=headers)
        assert r.status == 200, await r.text()
        answer = await r.json()
        transfer = answer.get("transfer")
    assert answer["detected"]["version"] == "1.3.0" and answer["size"] == len(data)
    bad = {**binary(client), "X-Upload-Total": "x"}
    assert (await client.post("/api/firmware/upload", data=b"x" * 10, headers=bad)).status == 400
    bad = {**binary(client), "X-Upload-Total": "100", "X-Upload-Transfer": "zz"}
    assert (await client.post("/api/firmware/upload", data=b"x" * 10, headers=bad)).status == 400
    big = {**binary(client), "X-Upload-Total": str(65 * 1024 * 1024)}
    assert (await client.post("/api/firmware/upload", data=b"x" * 10, headers=big)).status == 413
    assert (await client.post("/api/firmware/upload", data=b"x" * 20001, headers=binary(client))).status == 413
    mgr.import_max = 1000
    big = {**binary(client), "X-Upload-Total": "1001"}
    assert (await client.post("/api/firmware/import", data=b"x" * 10, headers=big)).status == 413


async def test_http_save_refuses_a_public_ip_download_base_url(client, mgr, net):
    """POST /api/settings names the reason in the error text and changes nothing."""
    for url, text in (("http://203.0.113.10:8098", "not in a private network"),
                      ("http://8.8.8.8 ", "http(s)://host:port expected"),
                      ("http://user:pw@192.168.1.2:8098", "without user name")):
        r = await client.post("/api/settings", json={"download_base_url": url}, headers=hdr(client))
        assert r.status == 400 and text in await r.text(), url
    assert mgr.download_base == "http://192.168.1.2:8098"


async def test_http_install_refused_with_a_stored_bad_download_base_url(net):
    """An address saved before the rule existed: state shows the issue, install and downgrade answer 409."""
    from helpers import make_manager, web_client
    for url, issue in (("http://203.0.113.10:8098", "not_private"), ("http://8.8.8.8 ", "invalid")):
        m = make_manager(net, download_base_url=url)
        c = await web_client(m)
        try:
            m.devices[A] = {"status": "ready", "sha256": "a" * 64, "gen": 2, "ip": "192.168.1.50"}
            m.devices[B] = {"status": "up-to-date", "gen": 2, "ip": "192.168.1.51"}
            state = await (await c.get("/api/state")).json()
            assert state["download_base"]["issue"] == issue and state["download_base"]["message"]
            _name, sha = store(m, "Plus1", "1.4.0")
            r = await c.post(f"/api/devices/{A}/install", json={"sha256": "a" * 64, "confirm": True}, headers=hdr(c))
            assert r.status == 409 and await r.text() == state["download_base"]["message"]
            m.allow_downgrade = True
            r = await c.post(f"/api/devices/{B}/install", json={"sha256": sha, "confirm": True, "downgrade": True,
                             "acknowledged": True}, headers=hdr(c))
            assert r.status == 409 and await r.text() == state["download_base"]["message"]
        finally:
            await c.close()


async def test_http_offer_now_lifts_the_hold_and_checks_the_device(client, mgr, net):
    """"Offer update now": 409 while nothing is held back or the check cannot start
    (the hold stays then); otherwise the hold of this version is lifted and the device
    checked, which provides it."""
    mgr.offer_after_days = 7
    net.builds["1.5.0"] = f"{datetime.date.today():%Y%m%d}-101500/1.5.0-gabc"
    await mgr.scan()
    r = await client.post(f"/api/devices/{B}/offer-now", json={}, headers=hdr(client))
    assert r.status == 409  # Hall is up to date
    mgr.device_checks[A] = "running"  # the check cannot start now: 409, the hold stays
    r = await client.post(f"/api/devices/{A}/offer-now", json={}, headers=hdr(client))
    assert r.status == 409 and "hold_released" not in mgr.devices[A]
    del mgr.device_checks[A]
    r = await client.post(f"/api/devices/{A}/offer-now", json={}, headers=hdr(client))
    assert r.status == 200
    for _ in range(100):
        if mgr.devices[A]["status"] == "ready":
            break
        await asyncio.sleep(0.01)
    assert mgr.devices[A]["status"] == "ready" and "hold" not in mgr.devices[A]


async def test_http_wifi_signal_and_restart_flag(client, mgr, net, monkeypatch):
    """Wi-Fi signal read now (a POST with the CSRF token: it contacts the Shelly); the
    install request passes "restart" – only after a failed installation – and refuses
    other values than true/false."""
    await mgr.scan()
    asked = []

    async def signal(*_args, **_kwargs):
        asked.append(True)
        return -71

    monkeypatch.setattr(shelly, "wifi_signal", signal)
    assert (await client.get(f"/api/devices/{A}/signal")).status == 405
    assert (await client.post(f"/api/devices/{A}/signal", json={})).status == 403  # no CSRF token
    assert not asked  # nothing was sent to the Shelly
    r = await client.post(f"/api/devices/{A}/signal", json={}, headers=hdr(client))
    assert r.status == 200 and await r.json() == {"rssi": -71}

    async def unreadable(*_args, **_kwargs):
        raise shelly.ShellyError("The device reported no usable Wi-Fi signal")

    monkeypatch.setattr(shelly, "wifi_signal", unreadable)  # the dialog shows "unknown"
    r = await client.post(f"/api/devices/{A}/signal", json={}, headers=hdr(client))
    assert r.status == 409
    started = []

    async def install(device_id, sha, approved_by, downgrade=False, restart_first=False):
        started.append(restart_first)
        return True

    monkeypatch.setattr(mgr, "install", install)
    body = {"sha256": mgr.devices[A]["sha256"], "confirm": True}
    r = await client.post(f"/api/devices/{A}/install", json={**body, "restart": "yes"}, headers=hdr(client))
    assert r.status == 400
    r = await client.post(f"/api/devices/{A}/install", json={**body, "restart": True}, headers=hdr(client))
    assert r.status == 400  # a restart first only after a failed installation
    mgr.devices[A]["install_failed"] = True
    r = await client.post(f"/api/devices/{A}/install", json={**body, "restart": True}, headers=hdr(client))
    assert r.status == 200
    await asyncio.sleep(0.01)
    assert started == [True]


async def test_http_after_update_seen(client, mgr):
    """"Seen" in the comparison after an update: marks it (the line below the firmware
    goes away); 409 without a comparison, 404 for an unknown device."""
    await mgr.scan()
    r = await client.post(f"/api/devices/{A}/after-update/seen", json={}, headers=hdr(client))
    assert r.status == 409
    mgr.devices[A]["after_update"] = {"at": 1, "changed_count": 1, "changed": [], "new": [], "new_count": 0}
    r = await client.post(f"/api/devices/{A}/after-update/seen", json={}, headers=hdr(client))
    assert r.status == 200 and mgr.devices[A]["after_update"]["seen"] is True
    r = await client.post("/api/devices/unknown/after-update/seen", json={}, headers=hdr(client))
    assert r.status == 404


# ---------------------------------------------------------------- Certificates of devices reached over HTTPS

CERT_ONE, CERT_TWO = bytes(range(32)), bytes(range(1, 33))  # certificates of the HTTPS test devices


async def test_certificate_probe_reads_the_presented_certificate(client, mgr, net):
    """POST /api/devices/{id}/certificate/probe: CSRF and JSON rules, reads the certificate
    now (kept as the one presented last) and answers the certificate view; 400 for a device
    reached over HTTP; 409 with the refusal text while work runs on the device."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    mgr.devices[B].pop("tls_seen")
    url = f"/api/devices/{B}/certificate/probe"
    assert (await client.post(url, json={})).status == 403
    r = await client.post(url, data="x", headers={**hdr(client), "Content-Type": "text/plain"})
    assert r.status == 415
    r = await client.post(url, json={}, headers=hdr(client))
    assert r.status == 200
    cert = await r.json()
    assert cert["state"] == "untrusted" and cert["seen"]["sha256"].startswith("00:01:02") and cert["sha256"] is None
    assert mgr.devices[B]["tls_seen"]["sha256"] == CERT_ONE.hex() and not mgr.device_checks  # no check started
    r = await client.post(f"/api/devices/{A}/certificate/probe", json={}, headers=hdr(client))
    assert r.status == 400 and await r.text() == "The Shelly is reached over HTTP – it has no certificate to review"
    mgr.reloading.add(B)
    r = await client.post(url, json={}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_core.BLOCKER_TEXTS["reloading"]
    mgr.reloading.discard(B)
    mgr.password_actions[B] = 1
    r = await client.post(url, json={}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.CERT_PASSWORD_RUNNING


async def test_probe_of_a_certificate_trusted_again_checks_the_device(client, mgr, net):
    """The probe finds the pinned certificate again after a changed one: the state is
    trusted and the device is checked in the background, so its error status clears."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    net.https[B] = CERT_TWO
    await mgr.check_device(B)
    assert mgr.devices[B]["status"] == "error" and manager_core.cert_state(mgr.devices[B]) == "changed"
    net.https[B] = CERT_ONE
    r = await client.post(f"/api/devices/{B}/certificate/probe", json={}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["state"] == "trusted"
    await wait_idle(mgr)
    assert mgr.devices[B]["status"] == "up-to-date" and manager_core.section_of(mgr.devices[B]) == "up_to_date"


async def test_certificate_trust_needs_confirmation_and_the_reviewed_certificate(client, mgr, net):
    """POST /api/devices/{id}/certificate/trust: only with confirm and the SHA-256 the user
    reviewed (400 otherwise); another certificate than the reviewed one is refused (409,
    nothing pinned); trusted: pinned, logged with the shortened fingerprint, and the device
    is checked in the background (its error clears)."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    url = f"/api/devices/{B}/certificate/trust"
    sha = CERT_ONE.hex()
    assert (await client.post(url, json={"confirm": True, "sha256": sha})).status == 403
    for body in ({"sha256": sha}, {"confirm": True}, {"confirm": True, "sha256": sha.upper()},
                 {"confirm": True, "sha256": sha, "acknowledged": "yes"}):
        r = await client.post(url, json=body, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete"
    r = await client.post(url, json={"confirm": True, "sha256": CERT_TWO.hex()}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.CERT_MOVED
    assert "tls" not in mgr.devices[B] and not mgr.device_checks
    r = await client.post(url, json={"confirm": True, "sha256": sha}, headers={**hdr(client), "X-Remote-User-Name": "alice"})
    assert r.status == 200
    cert = await r.json()
    assert cert["state"] == "trusted" and cert["sha256"] == ":".join(f"{b:02X}" for b in CERT_ONE) and cert["seen"] is None
    entry = next(e for e in reversed(mgr.events.entries) if e["kind"] == "device")
    assert entry["action"] == "certificate_trusted" and entry["fingerprint"] == "00:01:02:03…1E:1F"
    assert entry["device"] == "Hall" and entry.get("replaced") is None and entry["user"] == "alice"
    await wait_idle(mgr)
    assert mgr.devices[B]["status"] == "up-to-date" and mgr.devices[B]["tls"]["sha256"] == sha


async def test_changed_certificate_needs_the_acknowledgment(client, mgr, net):
    """A changed certificate is trusted only with acknowledged: true; the new pin replaces
    the old one (logged as replaced)."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(B, CERT_ONE.hex(), user="u")
    net.https[B] = CERT_TWO
    await mgr.check_device(B)
    assert manager_core.cert_state(mgr.devices[B]) == "changed"
    url = f"/api/devices/{B}/certificate/trust"
    body = {"confirm": True, "sha256": CERT_TWO.hex()}
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 400 and mgr.devices[B]["tls"]["sha256"] == CERT_ONE.hex()
    r = await client.post(url, json={**body, "acknowledged": True}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["state"] == "trusted"
    assert mgr.devices[B]["tls"]["sha256"] == CERT_TWO.hex() and "tls_seen" not in mgr.devices[B]
    entry = next(e for e in reversed(mgr.events.entries) if e["kind"] == "device")
    assert entry["replaced"] is True
    await wait_idle(mgr)


async def test_trust_is_refused_while_work_runs(client, mgr, net):
    """No trust while the device is busy, the full check, a backup run or a schedule run runs."""
    net.https[B] = CERT_ONE
    await mgr.scan()
    url = f"/api/devices/{B}/certificate/trust"
    body = {"confirm": True, "sha256": CERT_ONE.hex()}
    mgr.installing.add(B)
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_core.BLOCKER_TEXTS["installing"]
    mgr.installing.discard(B)
    mgr.backup_job = {"total": 1, "done": 0, "finished": False, "results": []}
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_core.BLOCKER_TEXTS["backup_running"]
    mgr.backup_job = None
    mgr.schedule_running = "Night"
    r = await client.post(url, json=body, headers=hdr(client))
    assert r.status == 409 and "Night" in await r.text()
    assert "tls" not in mgr.devices[B]


async def test_trust_all_certificates(client, mgr, net):
    """POST /api/devices/certificates/trust: confirm and acknowledged required, 1–200
    entries; untrusted devices are trusted, others skipped with the reason (changed, HTTP,
    unknown, busy), a certificate that changed meanwhile is an error of that device."""
    net.devices["0" * 31 + "d"] = ("Cellar", "192.168.1.13", "1.5.0", "1.5.0")
    net.devices["0" * 31 + "e"] = ("Attic", "192.168.1.14", "1.5.0", "1.5.0")
    d, e = "0" * 31 + "d", "0" * 31 + "e"
    for device_id in (B, C, d, e):
        net.https[device_id] = CERT_ONE
    await mgr.scan()
    await mgr.trust_certificate(C, CERT_ONE.hex(), user="u")
    net.https[C] = CERT_TWO
    await mgr.check_device(C)  # changed
    mgr.reloading.add(e)
    url = "/api/devices/certificates/trust"
    entries = [{"id": i, "sha256": CERT_ONE.hex()} for i in (B, C, A, "f" * 32, e)] + [{"id": d, "sha256": CERT_TWO.hex()}]
    for body in ({"devices": entries, "acknowledged": True}, {"devices": entries, "confirm": True}):
        r = await client.post(url, json=body, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete"
    for devices in ([], [{"id": B}], [{"id": B, "sha256": "x"}], "all", [{"id": B, "sha256": CERT_ONE.hex()}] * 201):
        r = await client.post(url, json={"devices": devices, "confirm": True, "acknowledged": True}, headers=hdr(client))
        assert r.status == 400
    r = await client.post(url, json={"devices": entries, "confirm": True, "acknowledged": True}, headers=hdr(client))
    assert r.status == 200
    results = {x["id"]: x for x in (await r.json())["results"]}
    assert results[B]["result"] == "ok" and results[B]["name"] == "Hall"
    assert results[C] == {"id": C, "name": "Garage", "result": "skipped", "message": manager_checks.CERT_SKIP_CHANGED}
    assert results[A]["message"] == manager_checks.CERT_NOT_HTTPS and results[A]["result"] == "skipped"
    assert results["f" * 32]["message"] == "Unknown device"
    assert results[e]["message"] == manager_core.BLOCKER_TEXTS["reloading"]
    assert results[d]["result"] == "error" and results[d]["message"] == manager_checks.CERT_MOVED
    assert mgr.devices[B]["tls"]["sha256"] == CERT_ONE.hex() and "tls" not in mgr.devices[d]
    assert mgr.devices[C]["tls"]["sha256"] == CERT_ONE.hex()  # a changed certificate stays for its own review
    mgr.reloading.discard(e)
    await wait_idle(mgr)
    assert mgr.devices[B]["status"] == "up-to-date"


# ---------------------------------------------------------------- HTTPS certificate made by the app


async def cert_ready(mgr, net):
    """Kitchen (A) on firmware 2.0.0 reached over HTTP: "Set up HTTPS certificate" is offered."""
    net.devices[A] = ("Kitchen", "192.168.1.10", "2.0.0", "2.0.0")
    await mgr.scan()
    assert mgr.cert_offer(A) == manager_checks.CERT_OFFER_SETUP


async def wait_cert_job(mgr):
    """Wait until the certificate job finished."""
    for _ in range(300):
        if mgr.cert_job is not None and mgr.cert_job["finished"]:
            return mgr.cert_job
        await asyncio.sleep(0.01)
    raise AssertionError("certificate job did not finish")


async def test_certificate_setup_route_runs_the_job(client, mgr, net, shelly_certs):
    """POST create with confirm, acknowledged and replace false: {"started": true}, the job runs
    in the background; the state shows cert_offer, cert_blocker, cert.origin and cert_job (no
    user); close drops the finished job ({"closed": true})."""
    await cert_ready(mgr, net)
    view = next(d for d in (await (await client.get("/api/state")).json())["devices"] if d["id"] == A)
    assert view["cert_offer"] == "setup" and view["cert_blocker"] is None and view["cert"] is None
    r = await client.post(f"/api/devices/{A}/certificate/create", json={"confirm": True, "acknowledged": True,
                                                                       "replace": False}, headers=hdr(client))
    assert r.status == 200 and await r.json() == {"started": True} and r.headers["Cache-Control"] == "no-store"
    await wait_cert_job(mgr)
    state = await (await client.get("/api/state")).json()
    job = state["cert_job"]
    assert job["ok"] is True and job["kind"] == "setup" and job["device"] == "Kitchen" and "user" not in job
    view = next(d for d in state["devices"] if d["id"] == A)
    assert view["cert"]["origin"] == "app" and view["cert"]["state"] == "trusted" and view["cert_offer"] == "manage"
    assert mgr.events.entries[-1]["action"] == "certificate_created"
    r = await client.post("/api/devices/certificate/close", json={}, headers=hdr(client))
    assert r.status == 200 and await r.json() == {"closed": True}
    assert (await (await client.get("/api/state")).json())["cert_job"] is None


async def test_certificate_routes_refuse_what_does_not_fit(client, mgr, net, shelly_certs):
    """409 with the text: replace on an http device and remove on it (CERT_STATE_MOVED), a device
    that cannot take one (CERT_NOT_SUPPORTED), another job running (CERT_JOB_RUNNING), a busy
    device (its blocker); close while the job runs leaves it."""
    await cert_ready(mgr, net)
    full = {"confirm": True, "acknowledged": True}
    for url, body in ((f"/api/devices/{A}/certificate/create", {**full, "replace": True}),
                      (f"/api/devices/{A}/certificate/remove", full)):
        r = await client.post(url, json=body, headers=hdr(client))
        assert r.status == 409 and await r.text() == manager_checks.CERT_STATE_MOVED
    r = await client.post(f"/api/devices/{B}/certificate/create", json={**full, "replace": False}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.CERT_NOT_SUPPORTED  # firmware 1.5.0
    mgr.password_actions[A] = 1
    r = await client.post(f"/api/devices/{A}/certificate/create", json={**full, "replace": False}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.CERT_PASSWORD_RUNNING
    del mgr.password_actions[A]
    mgr.reserve_certificate(A, manager_installs.CERT_SETUP, "u")  # running (not started here)
    r = await client.post(f"/api/devices/{A}/certificate/create", json={**full, "replace": False}, headers=hdr(client))
    assert r.status == 409 and await r.text() == manager_checks.CERT_JOB_RUNNING
    assert (await client.post("/api/devices/certificate/close", json={}, headers=hdr(client))).status == 200
    assert mgr.cert_job is not None and not mgr.cert_job["finished"]
    await mgr.run_certificate_job()


async def test_certificate_remove_route(client, mgr, net, shelly_certs):
    """POST remove on a trusted https device: started; afterwards the device shows the factory
    certificate for review (after "factory")."""
    net.https[B] = bytes(range(32))
    net.devices[B] = ("Hall", "192.168.1.11", "2.0.0", "2.0.0")
    await mgr.scan()
    await mgr.trust_certificate(B, bytes(range(32)).hex(), user="u")
    await mgr.check_device(B)
    r = await client.post(f"/api/devices/{B}/certificate/remove", json={"confirm": True, "acknowledged": True},
                          headers=hdr(client))
    assert r.status == 200 and await r.json() == {"started": True}
    job = await wait_cert_job(mgr)
    assert job["ok"] is True and job["after"] == "factory"
    view = next(d for d in (await (await client.get("/api/state")).json())["devices"] if d["id"] == B)
    assert view["cert"]["state"] == "untrusted" and view["cert_offer"] is None


# ---------------------------------------------------------------- "Try again" and the recently updated card


async def test_try_again_at_a_new_address_checks_the_device(client, mgr, net, monkeypatch):
    """POST /api/devices/{id}/probe: a device that answers at a new address from Home
    Assistant is checked in the background (step check ok) and takes over the address;
    while its check cannot start the step names the reason and no check runs."""
    net.asleep.add(A)
    await mgr.scan()
    net.asleep.discard(A)
    net.devices[A] = ("Kitchen", "192.168.1.30", "1.4.0", "1.5.0")

    async def port_ok(_ip, _port):
        return 0.01

    async def answers(_session, _origin):
        return 0.1

    monkeypatch.setattr(shelly, "port_open", port_ok)
    monkeypatch.setattr(shelly, "answers", answers)
    url = f"/api/devices/{A}/probe"
    mgr.reserve_check("all")
    r = await client.post(url, json={}, headers=hdr(client))
    assert r.status == 200 and (await r.json())["check"]["state"] == "skipped" and not mgr.device_checks
    mgr.progress = None
    r = await client.post(url, json={}, headers={**hdr(client), "X-Remote-User-Name": "alice"})
    steps = await r.json()
    assert r.status == 200 and steps["address"]["moved"] is True and steps["check"] == {"state": "ok"}
    await wait_idle(mgr)
    assert mgr.devices[A]["origin"] == "http://192.168.1.30" and mgr.devices[A]["status"] == "ready"
    entry = [e for e in mgr.events.entries if e["kind"] == "check"][-1]
    assert entry["user"] == "alice" and entry["devices"] == 1
    r = await client.post(url, json={}, headers=hdr(client))
    steps = await r.json()
    assert steps["address"]["moved"] is False and "check" not in steps and not mgr.device_checks


async def test_confirmed_installation_goes_to_recently_updated(client, mgr, net, updating):
    """/api/state: a confirmed installation (also of a beta version) is shown in the recently
    updated section with status "updated" until the next check, which decides then; the
    device stays in the card while it is checked. An unconfirmed installation stays in
    the updates."""

    async def rows():
        state = await (await client.get("/api/state")).json()
        return {d["id"]: d for d in state["devices"]}

    await mgr.scan()
    assert await mgr.install(A, mgr.devices[A]["sha256"], "alice") is True
    assert await mgr.install(C, mgr.devices[C]["sha256"], "alice") is True
    mgr.devices[C]["beta"] = True  # a beta version installed
    row = (await rows())[A]
    assert (row["section"], row["status_shown"], row["installed_recently"]) == ("updated", "updated", True)
    assert (await rows())[C]["section"] == "updated"
    seen = []
    real = mgr._check_entry

    async def spy(*args, **kwargs):
        seen.append((await rows())[A]["section"])
        return await real(*args, **kwargs)

    mgr._check_entry = spy
    await mgr.check_device(A)
    assert seen == ["updated"] and (await rows())[A]["section"] == "up_to_date"
    net.offer_version = "1.6.0"  # the next check finds a newer version for C
    await mgr.scan()
    row = (await rows())[C]
    assert row["section"] == "updates" and row["status_shown"] == "ready"
    updating["accept"] = False  # the Shelly keeps its version: unconfirmed
    assert await mgr.install(B, mgr.devices[B]["sha256"], "alice") is False
    row = (await rows())[B]
    assert mgr.devices[B]["status"] == manager_core.STATUS_UNCLEAR and row["section"] == "updates"


async def test_http_settings_refresh_names_the_setting(client, mgr, net):
    """POST /api/devices/{id}/settings/refresh: "setting" is one of the settings with a dialog
    or missing (null counts as missing); anything else is 400 and contacts no device."""
    await mgr.scan()
    url, net.asked[:] = f"/api/devices/{A}/settings/refresh", []
    for setting in ("", "Cloud", "cloud ", "outputs", "auth_enabled", True, 1, ["cloud"], {"cloud": 1}):
        r = await client.post(url, json={"setting": setting}, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Unknown setting", setting
    assert (await client.post(url, json=["cloud"], headers=hdr(client))).status == 400
    assert (await client.post(url, json={"setting": "cloud"})).status == 403
    assert net.asked == []
    for body in ({}, {"setting": None}, *({"setting": s} for s in manager_devices.DIALOG_SETTINGS)):
        r = await client.post(url, json=body, headers=hdr(client))
        assert r.status == 200 and (await r.json())["ntp"] == "time.local", body


async def test_http_one_setting_on_multiple_devices(client, mgr, net, monkeypatch):
    """POST /api/devices/settings: an invalid request is 400 with its text and contacts no
    device; a valid one answers the result per device (an error of a device stays inside)."""
    await mgr.scan()
    written = []

    async def write(_session, _gen, origin, changes, _auth=None):
        if origin.endswith(".11"):
            raise shelly.ShellyError("Device refused it")
        written.append((origin, changes))
        return origin.endswith(".10")

    async def read(*_args, **_kwargs):
        return {"debug_ws": bool(written)}

    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(shelly, "read_settings", read)
    for dev_id in (A, B, C):
        mgr.devices[dev_id]["debug_ws"] = False
    good = {"setting": "debug_ws", "value": True, "devices": [A, B], "confirm": True}
    for change, text in (
        ({"setting": "aop"}, "Unknown setting"),
        ({"confirm": None}, "Confirmation required"),
        ({"setting": "ap", "value": True}, "The access point can only be turned off on multiple devices"),
        ({"value": "yes"}, "Invalid websocket debug log (true or false)"),
        ({"devices": []}, "Choose at least one device"),
        ({"devices": [A, "f" * 32]}, "Unknown device in the selection"),
    ):
        r = await client.post("/api/devices/settings", json={**good, **change}, headers=hdr(client))
        assert r.status == 400 and await r.text() == text, change
    assert written == []
    assert (await client.post("/api/devices/settings", json=good)).status == 403
    r = await client.post("/api/devices/settings", json=good, headers=hdr(client))
    assert r.status == 200
    results = (await r.json())["results"]
    assert [(x["id"], x["result"], x["restart_required"]) for x in results] == [(A, "ok", True), (B, "error", False)]
    assert results[1]["message"] == "Device refused it – nothing changed"
    assert written == [("http://192.168.1.10", {"debug_ws": True})]
    assert mgr.events.entries[-1]["event"] == "run" and mgr.events.entries[-1]["setting"] == "Websocket debug log"


async def test_http_certificates_on_multiple_devices(client, mgr, monkeypatch):
    """POST /api/devices/certificates/create: needs confirm and acknowledged (400), reserves
    the run synchronously (its refusals 400 / 409 with their text) and runs it in the
    background; answers the number of devices, never cached."""
    calls = []
    refusal = {"error": None}

    def reserve(device_ids, user):
        calls.append(("reserve", device_ids, user))
        if refusal["error"] is not None:
            raise refusal["error"]
        return list(dict.fromkeys(device_ids))

    async def run():
        calls.append(("run",))

    monkeypatch.setattr(mgr, "reserve_certificate_run", reserve, raising=False)
    monkeypatch.setattr(mgr, "run_certificate_run", run, raising=False)
    url = "/api/devices/certificates/create"
    full = {"confirm": True, "acknowledged": True, "devices": [A, B, A]}
    for body in ({"acknowledged": True, "devices": [A]}, {"confirm": True, "devices": [A]},
                 {"confirm": True, "acknowledged": "true", "devices": [A]}):
        r = await client.post(url, json=body, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete", body
    assert calls == []
    r = await client.post(url, json=full, headers=hdr(client))
    assert r.status == 200 and await r.json() == {"started": True, "total": 2}
    assert r.headers["Cache-Control"] == "no-store"
    for _ in range(5):
        await asyncio.sleep(0)
    assert calls[0][0] == "reserve" and calls[0][1] == [A, B, A] and ("run",) in calls
    for error, status in ((ValueError("Choose at least one device"), 400),
                          (manager_core.ShellyError("Another certificate job is running"), 409)):
        refusal["error"] = error
        calls.clear()
        r = await client.post(url, json=full, headers=hdr(client))
        assert r.status == status and await r.text() == str(error)
        await asyncio.sleep(0)
        assert ("run",) not in calls


async def test_restart_and_new_name_need_confirm(client, mgr, monkeypatch):
    """POST /api/devices/{id}/restart and a new name in /settings need {"confirm": true} (400
    "Confirmation incomplete" otherwise, nothing reaches the Shelly); other settings do not,
    and confirm is never sent to the Shelly as a setting."""
    await mgr.scan()
    restarts, written = [], []

    async def restart(_session, _gen, origin, _auth=None):
        restarts.append(origin)

    async def write(_session, _gen, origin, clean, _auth=None):
        written.append((origin, clean))
        return False

    async def watch(_device_id):
        mgr._restart_ended(A)

    monkeypatch.setattr(shelly, "restart", restart)
    monkeypatch.setattr(shelly, "write_settings", write)
    monkeypatch.setattr(mgr, "watch_restart", watch)
    url = f"/api/devices/{A}"
    for body in ({}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}):
        r = await client.post(f"{url}/restart", json=body, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete", body
        r = await client.post(f"{url}/settings", json={"name": "New", **body}, headers=hdr(client))
        assert r.status == 400 and await r.text() == "Confirmation incomplete", body
    assert restarts == [] and written == [] and not mgr.restarting
    assert (await client.post(f"{url}/restart", json={"confirm": True})).status == 403  # no CSRF token
    r = await client.post(f"/api/devices/{'f' * 32}/restart", json={"confirm": True}, headers=hdr(client))
    assert r.status == 404
    r = await client.post(f"{url}/settings", json={"name": "New", "confirm": True}, headers=hdr(client))
    assert r.status == 200
    r = await client.post(f"{url}/settings", json={"eco": True}, headers=hdr(client))
    assert r.status == 200
    assert [clean for _origin, clean in written] == [{"name": "New"}, {"eco": True}]
    r = await client.post(f"{url}/restart", json={"confirm": True}, headers=hdr(client))
    assert r.status == 200 and await r.json() == {"started": True} and restarts == ["http://192.168.1.10"]
