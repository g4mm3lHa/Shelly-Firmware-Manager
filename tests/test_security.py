"""Security rules of both web servers.

UI app: strict CSP, no Server banner, 32 KB limit for JSON bodies, no secrets in the
settings view. Download server: only provided files, sandbox CSP, no other paths, no
Server banner, no request bodies. No network: test servers on 127.0.0.1 only."""

import asyncio
import logging
import re
import sys
import time

import download_server
import main
import pytest
import shelly
from aiohttp.log import server_logger
from aiohttp.test_utils import TestClient, TestServer
from conftest import A
from helpers import chunks, stage_import, stage_upload


async def test_ui_page_headers(client):
    """The page carries the strict CSP and no Server header."""
    page = await client.get("/")
    assert page.status == 200
    csp = page.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "frame-ancestors 'self'" in csp
    assert "Server" not in page.headers
    assert page.headers["Cache-Control"] == "no-store" and page.headers["X-Content-Type-Options"] == "nosniff"


async def test_ui_json_body_limit(client):
    """A JSON body above 32 KB is refused before any handler runs."""
    r = await client.post(
        "/api/logs/clear",
        data="{" + " " * 40000 + "}",
        headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json"},
    )
    assert r.status == 413


async def test_settings_view_has_no_secrets(client):
    """The settings view only contains option keys of config.yaml."""
    settings = await (await client.get("/api/settings")).json()
    assert "shelly_password" not in settings and "download_base_url" in settings


async def test_device_passwords_never_reach_files_state_api_or_log(client, mgr, net, caplog):
    """Device passwords: neither a Gen1 password nor a Gen2+ HA1 – nor the key of the app that
    seals them – is readable in the password file, the state file, the state and settings
    answers or the log, also not when the passwords are opened again at the next start."""
    import data_paths
    import manager
    import shelly
    from conftest import OPTIONS, A, B

    ha1 = shelly.gen2_ha1("shellyplus1-bb", "Secret-Gen2")
    await mgr.scan()
    with caplog.at_level(logging.DEBUG):
        mgr.credentials.store(A, shelly.DeviceAuth(gen=1, password="Secret-Gen1", user="ops-1"))
        mgr.credentials.store(B, shelly.DeviceAuth(gen=2, realm="shellyplus1-bb", ha1=ha1))
        mgr.save()
        answers = [await (await client.get(path)).text() for path in ("/api/state", "/api/settings")]
        again = manager.Manager(dict(OPTIONS), session=None, token="t")
    assert again.credentials.auth_for(A, 1).password == "Secret-Gen1" and again.credentials.auth_for(B, 2).ha1 == ha1
    files = [data_paths.CREDENTIALS_FILE.read_text(), data_paths.STATE_FILE.read_text()]
    for text in [*answers, *files, caplog.text]:
        assert not any(secret in text for secret in ("Secret-Gen1", "Secret-Gen2", ha1, mgr.backups.key.hex()))
    assert '"password_set":true' in answers[0].replace(" ", "")


@pytest.fixture
async def dl(mgr, monkeypatch):
    """Test client of the download server (serving files see test_install)."""
    async with TestClient(TestServer(download_server.build_download_app(mgr))) as c:
        yield c


async def test_download_server_serves_nothing_unprovided(dl, mgr):
    """Unprovided file, other paths and bodies: 404/405/413, always with the sandbox CSP."""
    r = await dl.get("/" + "a" * 64 + ".bin")
    assert r.status == 404
    assert "sandbox" in r.headers["Content-Security-Policy"] and "Server" not in r.headers
    assert (await dl.get("/index.html")).status == 404
    assert (await dl.get("/../" + "a" * 64 + ".bin")).status == 404
    assert (await dl.post("/" + "a" * 64 + ".bin", data=b"x")).status in (405, 413)
    assert mgr.downloads == {}  # nothing recorded for unknown files



async def _raw_request(port, data):
    """Send raw bytes to 127.0.0.1:port and read the answer until the server closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


async def test_invalid_http_requests_are_logged_once_per_client(dl, caplog):
    """Download server (and UI port): a request aiohttp's HTTP parser refuses gets its 400
    from aiohttp, but leaves no error with traceback in the log: the first one of a client
    is one warning naming the parser error, the next ones in the window are only counted.
    The filter is the one main installs on aiohttp's server log."""
    installed = [f for f in server_logger.filters if isinstance(f, download_server.ParserErrorLog)]
    assert len(installed) == 1
    parser_log = installed[0]
    parser_log.rejects.clients.clear()  # no window left from another test
    bad = b"GET /x HTTP/1.1\r\nHost: a\r\nBroken header line\r\n\r\n"
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            assert (await _raw_request(dl.server.port, bad)).split(b"\r\n")[0].endswith(b" 400 Bad Request")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].startswith("Invalid HTTP request rejected: ")
    assert warnings[0].endswith(" from 127.0.0.1")
    assert parser_log.rejects.clients["127.0.0.1"][1] == 2  # counted for the next warning


def test_parser_error_log_lets_other_records_pass():
    """Download server: records of aiohttp's server log without a parser error pass the filter."""
    parser_log = download_server.ParserErrorLog()
    try:
        raise ValueError("handler error")
    except ValueError:
        record = logging.LogRecord("aiohttp.server", logging.ERROR, "", 0, "Error handling request from %s",
                                   ("10.0.0.5",), sys.exc_info())
    assert parser_log.filter(record) is True
    plain = logging.LogRecord("aiohttp.server", logging.WARNING, "", 0, "text", None, None)
    assert parser_log.filter(plain) is True and parser_log.rejects.clients == {}


async def test_idle_connections_to_the_download_server_are_closed(mgr, monkeypatch):
    """Download server: a connection that stays idle after an answer is closed after the
    keep-alive limit of the site (main.DOWNLOAD_KEEPALIVE_S, 30 s; shortened here)."""
    assert main.DOWNLOAD_KEEPALIVE_S == 30
    runner = await main.start_site(download_server.build_download_app(mgr), 0, 0.2)
    try:
        port = runner.addresses[0][1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /index.html HTTP/1.1\r\nHost: a\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 404")
        length = int(re.search(rb"Content-Length: (\d+)", head).group(1))
        await reader.readexactly(length)
        started = time.monotonic()
        assert await asyncio.wait_for(reader.read(), 5) == b""  # closed by the server
        assert time.monotonic() - started < 3
        writer.close()
    finally:
        await runner.cleanup()


async def _closed_by_server(reader):
    """True if the server closed (or reset) the connection without an answer within 2 s."""
    try:
        return await asyncio.wait_for(reader.read(), 2) == b""
    except ConnectionResetError:
        return True


async def _answers_404(reader, writer):
    """One request on an open connection gets its 404 answer (head only)."""
    writer.write(b"GET /index.html HTTP/1.1\r\nHost: a\r\n\r\n")
    await writer.drain()
    return (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)).startswith(b"HTTP/1.1 404")


@pytest.mark.parametrize(("total", "per_client"), [(64, 2), (2, 8)])
async def test_open_connections_to_the_download_server_are_capped(mgr, monkeypatch, caplog, total, per_client):
    """Download server: open connections are limited in all (MAX_CONNECTIONS) and per client
    address (MAX_CONNECTIONS_PER_CLIENT; both shortened here); a connection beyond a limit is
    closed at once without an answer and logged as one warning, the admitted ones keep
    working, and a closed connection frees its place."""
    assert (download_server.MAX_CONNECTIONS, download_server.MAX_CONNECTIONS_PER_CLIENT) == (128, 40)
    monkeypatch.setattr(download_server, "MAX_CONNECTIONS", total)
    monkeypatch.setattr(download_server, "MAX_CONNECTIONS_PER_CLIENT", per_client)
    runner = await main.start_site(download_server.build_download_app(mgr), 0, 5, capped=True)
    opened = []
    try:
        port = runner.addresses[0][1]
        for _ in range(2):
            opened.append(await asyncio.open_connection("127.0.0.1", port))
            await asyncio.sleep(0.05)  # admitted before the next one arrives
        with caplog.at_level(logging.WARNING):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            assert await _closed_by_server(reader)
            writer.close()
        refused = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Connection refused: limit of 2")]
        assert len(refused) == 1 and refused[0].endswith(" from 127.0.0.1")
        assert all([await _answers_404(*pair) for pair in opened])
        opened.pop()[1].close()
        await asyncio.sleep(0.1)
        opened.append(await asyncio.open_connection("127.0.0.1", port))
        assert await _answers_404(*opened[-1])
    finally:
        for _reader, writer in opened:
            writer.close()
        await runner.cleanup()


async def test_parallel_installations_from_one_address_fit_the_connection_limit(mgr):
    """Download server: Shellys behind a NAT router share one address – the largest number
    of parallel installations (option max_parallel_installs) plus one connection per
    installation for a retry, all from one address, are admitted and answered."""
    import app_options

    most = app_options.INT_RANGES["max_parallel_installs"][1]
    runner = await main.start_site(download_server.build_download_app(mgr), 0, 5, capped=True)
    opened = []
    try:
        port = runner.addresses[0][1]
        for _ in range(2 * most):
            opened.append(await asyncio.open_connection("127.0.0.1", port))
        await asyncio.sleep(0.1)
        assert all([await _answers_404(*pair) for pair in opened])
    finally:
        for _reader, writer in opened:
            writer.close()
        await runner.cleanup()


async def test_refusals_carry_the_security_headers(client, mgr):
    """Answers of the access checks themselves – wrong CSRF token, wrong content
    type – carry the same headers as every other answer."""
    wrong_token = await client.post("/api/scan", json={}, headers={"X-CSRF-Token": "0" * 64})
    wrong_type = await client.post("/api/scan", data="x", headers={"X-CSRF-Token": client.csrf, "Content-Type": "text/plain"})
    assert (wrong_token.status, wrong_type.status) == (403, 415)
    for answer in (wrong_token, wrong_type):
        assert "default-src 'none'" in answer.headers["Content-Security-Policy"]
        assert answer.headers["X-Content-Type-Options"] == "nosniff" and "Server" not in answer.headers


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ({"X-CSRF-Token": "ü" * 64}, b"{}", 403),  # non-ASCII token: wrong token, no error
        ({"Content-Type": "application/json; charset=x-unknown"}, b"{}", 400),  # unknown charset
        ({}, b'{"confirm": ' + b"[" * 50000 + b"]" * 50000 + b"}", 413),  # too large anyway
        ({}, b"[" * 20000, 400),  # nested too deeply (RecursionError in json)
    ],
    ids=["non-ascii-token", "unknown-charset", "too-large", "too-deep"],
)
async def test_odd_requests_are_refused_with_the_security_headers(client, headers, body, status):
    """Odd but small requests are refused as client errors (never a 500), with the headers."""
    answer = await client.post(
        "/api/logs/clear", data=body,
        headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json", **headers},
    )
    assert answer.status == status
    assert "default-src 'none'" in answer.headers["Content-Security-Policy"]


async def test_non_ascii_tokens_of_transfers_are_unknown_tokens(client, mgr):
    """A token with other characters while an upload and an import are staged: an
    unknown token (409), never an error of the comparison."""
    await stage_upload(mgr, chunks(b"u" * 5000), "fw.bin", 5000)
    await stage_import(mgr, chunks(b"PK\x05\x06" + b"\0" * 18), 22)
    await mgr.stage_backup_store_import_part(chunks(b"PK\x05\x06" + b"\0" * 18), 22, 22, 0, None)
    for path in ("/api/firmware/upload/confirm", "/api/firmware/import/check", "/api/firmware/import/confirm",
                 "/api/backups/store/import/check", "/api/backups/store/import/confirm"):
        answer = await client.post(path, json={"token": "ü" * 32, "type": "Plus1", "version": "1.0.0", "password": "x"},
                                   headers={"X-CSRF-Token": client.csrf})
        assert answer.status == 409, path


async def test_foreign_address_is_refused_with_the_security_headers(mgr):
    """A request that does not come from the Ingress proxy gets 403 with the headers."""
    import web_ui

    async with TestClient(TestServer(web_ui.build_ui_app(mgr, ingress_ip="172.30.32.2"))) as c:
        answer = await c.get("/")
        assert answer.status == 403 and "default-src 'none'" in answer.headers["Content-Security-Policy"]


async def test_unexpected_error_is_answered_without_details(client, mgr, monkeypatch):
    """An error no handler expects: 500 with the headers, the error type only – the
    details go to the app log."""
    def broken():
        raise RuntimeError("internal detail")

    monkeypatch.setattr(mgr, "firmware_list", broken)
    answer = await client.get("/api/firmware")
    text = await answer.text()
    assert answer.status == 500 and "RuntimeError" in text and "internal detail" not in text
    assert "default-src 'none'" in answer.headers["Content-Security-Policy"]


async def test_ids_from_the_url_take_no_trailing_line_break(client, mgr, net):
    """A device ID or file name followed by an encoded line break is unknown."""
    await mgr.scan()
    device = next(iter(mgr.devices))
    name = next(iter(mgr.firmware))
    assert (await client.get(f"/api/devices/{device}/changelog")).status == 200
    assert (await client.get(f"/api/devices/{device}%0A/changelog")).status == 404
    assert (await client.get(f"/api/firmware/{name}/changelog")).status == 200
    assert (await client.get(f"/api/firmware/{name}%0A/changelog")).status == 404


async def test_certificate_routes_need_the_csrf_token_and_fit_the_body_limit(client, mgr, net):
    """The certificate routes refuse writes without the CSRF token; "Trust all" with the
    largest allowed selection (200 devices) stays below the 32 KB body limit."""
    from conftest import B

    net.https[B] = bytes(range(32))
    await mgr.scan()
    for url in (f"/api/devices/{B}/certificate/probe", f"/api/devices/{B}/certificate/trust", "/api/devices/certificates/trust"):
        assert (await client.post(url, json={"confirm": True})).status == 403
    devices = [{"id": f"{i:032x}", "sha256": "ab" * 32} for i in range(1000, 1200)]
    r = await client.post("/api/devices/certificates/trust", json={"devices": devices, "confirm": True, "acknowledged": True},
                          headers={"X-CSRF-Token": client.csrf})
    assert r.status == 200 and all(x["result"] == "skipped" for x in (await r.json())["results"])


async def test_state_never_carries_the_raw_certificate_fields(client, mgr, net):
    """The pin and the certificate of the last attempt reach the UI only as the
    certificate view (fingerprints "AB:CD:…"), never as the stored fields."""
    from conftest import B

    net.https[B] = bytes(range(32))
    await mgr.scan()
    await mgr.trust_certificate(B, bytes(range(32)).hex(), user="u")
    text = await (await client.get("/api/state")).text()
    assert '"tls"' not in text and '"tls_seen"' not in text and bytes(range(32)).hex() not in text
    assert '"state": "trusted"' in text.replace('":"', '": "')


async def test_certificate_job_routes_need_csrf_ingress_and_both_flags(client, mgr, net):
    """Set up / replace / remove a certificate and closing its result: no CSRF token 403, a
    request not from the Ingress proxy 403, without confirm or acknowledged (or replace not a
    bool) 400 "Confirmation incomplete" – nothing reserved, nothing sent."""
    import web_ui
    from conftest import A

    net.devices[A] = ("Kitchen", "192.168.1.10", "2.0.0", "2.0.0")
    await mgr.scan()
    routes = (f"/api/devices/{A}/certificate/create", f"/api/devices/{A}/certificate/remove",
              "/api/devices/certificate/close")
    full = {"confirm": True, "acknowledged": True, "replace": False}
    for url in routes:
        assert (await client.post(url, json=full)).status == 403
    async with TestClient(TestServer(web_ui.build_ui_app(mgr, ingress_ip="172.30.32.2"))) as foreign:
        for url in routes:
            assert (await foreign.post(url, json=full, headers={"X-CSRF-Token": client.csrf})).status == 403
    headers = {"X-CSRF-Token": client.csrf}
    for body in ({"acknowledged": True, "replace": False}, {"confirm": True, "replace": False},
                 {"confirm": True, "acknowledged": False, "replace": False},
                 {"confirm": True, "acknowledged": True}, {"confirm": True, "acknowledged": True, "replace": "no"},
                 {"confirm": "true", "acknowledged": True, "replace": False}):
        r = await client.post(routes[0], json=body, headers=headers)
        assert r.status == 400 and await r.text() == "Confirmation incomplete", body
    for body in ({"acknowledged": True}, {"confirm": True}, {"confirm": True, "acknowledged": 1}):
        r = await client.post(routes[1], json=body, headers=headers)
        assert r.status == 400 and await r.text() == "Confirmation incomplete", body
    assert (await client.post(f"/api/devices/{'f' * 32}/certificate/create", json=full, headers=headers)).status == 404
    assert mgr.cert_job is None and not mgr.restarting


async def test_multi_device_routes_need_csrf_and_ingress_and_fit_the_body_limit(client, mgr, net):
    """One setting / certificates on multiple devices: no CSRF token 403, a request not from
    the Ingress proxy 403 – nothing written, nothing reserved; the largest selection (500
    device IDs) stays below the 32 KB body limit."""
    import web_ui
    from conftest import A

    await mgr.scan()
    before = len(mgr.events.entries)
    routes = {
        "/api/devices/settings": {"setting": "eco", "value": True, "devices": [A], "confirm": True},
        "/api/devices/certificates/create": {"devices": [A], "confirm": True, "acknowledged": True},
    }
    for url, body in routes.items():
        assert (await client.post(url, json=body)).status == 403
    async with TestClient(TestServer(web_ui.build_ui_app(mgr, ingress_ip="172.30.32.2"))) as foreign:
        for url, body in routes.items():
            assert (await foreign.post(url, json=body, headers={"X-CSRF-Token": client.csrf})).status == 403
    assert len(mgr.events.entries) == before and mgr.cert_job is None
    many = [f"{i:032x}" for i in range(1000, 1500)]
    r = await client.post("/api/devices/settings", json={**routes["/api/devices/settings"], "devices": many},
                          headers={"X-CSRF-Token": client.csrf})
    assert r.status == 400 and await r.text() == "Unknown device in the selection"


async def test_connection_test_after_a_failure_serves_no_file(dl, mgr, monkeypatch):
    """The test after a failed installation follows the rules of the user's test: its address
    answers only the device of the installation, once, with a short text – and is gone
    afterwards; the firmware file stays bound to the installation."""
    await mgr.scan()
    dev = mgr.devices[A]
    seen = []

    async def same_device(*_args):
        return None

    async def fetch(_session, _origin, url, _auth=None):
        seen.append("/connection-test/" + url.rsplit("/", 1)[1])
        for client in ("192.168.1.99", "127.0.0.1", "127.0.0.1"):  # another device, the device, once more
            mgr._test["ip"] = "127.0.0.1" if client == "127.0.0.1" else client
            answer = await dl.get(seen[0])
            seen.append((answer.status, await answer.text()))
        return {"code": 200, "message": "OK"}

    monkeypatch.setattr(mgr, "_known_device", same_device)
    monkeypatch.setattr(shelly, "fetch_test", fetch)
    text = await mgr._test_after_failure(A, dev, shelly.OtaError("failed"), "alice")
    assert "passed" in text and [s for s, _ in seen[1:]] == [404, 200, 404]
    assert seen[2][1] == download_server.TEST_ANSWER
    assert mgr._test is None and (await dl.get(seen[0])).status == 404
    assert (await dl.get("/" + dev["file"])).status == 404  # provided, but no installation runs
