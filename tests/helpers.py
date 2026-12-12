"""Shared helpers of the test modules (plain functions and a local test server, no fixtures)."""

import asyncio
import hashlib
import io
import json
import re
import socket
import struct
import zipfile

import data_paths
import manager
import manager_core
import web_ui
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from conftest import OPTIONS


def make_manager(net, **options):
    """Manager with custom options (net fixture patches files and network)."""
    m = manager.Manager({**OPTIONS, **options}, session=None, token="t")
    m.first_start_open = False
    m.notify = lambda *_a: asyncio.sleep(0, True)
    m._battery_devices = lambda: asyncio.sleep(0, set(net.ha_battery))
    m._ha_setup_state = lambda: asyncio.sleep(0, (list(net.ha_entries), list(net.ha_flows)))
    m._area_registry = net.area_registry
    return m


async def web_client(m):
    """Test client of the UI app with the CSRF token."""
    client = TestClient(TestServer(web_ui.build_ui_app(m, ingress_ip="127.0.0.1")))
    await client.start_server()
    page = await (await client.get("/")).text()
    client.csrf = re.search(r'name="csrf" content="([0-9a-f]{64})"', page).group(1)
    return client


async def reset_after_head(client, path):
    """A browser that reads only the head of the answer to GET path and resets the connection (RST)
    while the server waits for room in its full send buffer – as the WebView of the Home Assistant app
    on Android with a download (it hands the link to the download manager of the system). Raw socket
    client against the server of client; returns the head."""
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)  # the server's writer pauses soon
        sock.setblocking(False)
        async with asyncio.timeout(10):
            await loop.sock_connect(sock, (client.host, client.port))
            await loop.sock_sendall(sock, f"GET {path} HTTP/1.1\r\nHost: {client.host}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:  # the response head only, the file stays unread
                received = await loop.sock_recv(sock, 1024)
                if not received:
                    raise AssertionError("connection closed")
                head += received
            while not any(c.writing_paused for c in client.server.runner.server.connections):
                await asyncio.sleep(0.02)  # the handler waits in drain()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close sends RST
    return head


class AppServer(TestServer):
    """Test server whose handlers run on when the client goes away, as in main.start_site
    (the default test server cancels them instead)."""

    async def _make_runner(self, **kwargs):
        return web.AppRunner(self.app, **{**kwargs, "handler_cancellation": False})


def without_url():
    """Options as delivered by the Supervisor when download_base_url is unset."""
    return {k: v for k, v in OPTIONS.items() if k != "download_base_url"}


def binary(c, name="fw.zip"):
    return {"X-CSRF-Token": c.csrf, "Content-Type": "application/octet-stream", "X-Filename": name}


async def chunks(data, size=4096):
    """Async iterator over data, like a streamed request body."""
    for i in range(0, len(data), size):
        await asyncio.sleep(0)
        yield data[i : i + size]


def firmware_zip(manifest=None, size=5000):
    """A small ZIP as a Gen2+ firmware file, optionally with manifest.json."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        if manifest is not None:
            archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("app.bin", b"\x00" * size)
    return buf.getvalue()


def store(mgr, fw_type, version, gen=2, source=manager_core.SOURCE_DOWNLOAD, content=None):
    """Put a firmware file into the store (as a check or an upload would)."""
    data = content or (f"{fw_type}-{version}-".encode() * 2000)
    sha = hashlib.sha256(data).hexdigest()
    name = f"{sha}.zip"
    (data_paths.FW_DIR / name).write_bytes(data)
    mgr._register_firmware(name, fw_type, gen, version, sha, len(data), True, source=source)
    return name, sha


async def stage_upload(mgr, body, filename, length, user="unknown"):
    """Step 1 of a manual upload in one request (the whole file as one part); the UI always sends parts."""
    if not isinstance(length, int) or length < 1:
        raise ValueError("Firmware file implausibly small")
    result = await mgr.stage_upload_part(body, filename, length, length, 0, None, user)
    if "token" not in result:
        raise ValueError("Upload incomplete")
    return result


async def stage_import(mgr, body, length):
    """Step 1 of a store import in one request (the whole file as one part); the UI always sends parts."""
    if not isinstance(length, int) or length < 1:
        raise ValueError("Empty file")
    result = await mgr.stage_import_part(body, length, length, 0, None)
    if "token" not in result:
        raise ValueError("Transfer incomplete")
    return result


class OtherShelly:
    """Another Shelly on a local HTTP server, for the address of a listed device: /shelly
    answers info (a Gen2+ answer may leave out app, ver and fw_id, so that the real
    shelly.device_info would ask Shelly.GetDeviceInfo); every other path asks for a password
    like the real devices – Gen2+ with a Digest challenge in realm, Gen1 with Basic – and
    never accepts one. requests: (method, path with query, Authorization header) of every
    request; signed: those that carried credentials."""

    def __init__(self, info, realm=None):
        self.info, self.realm = info, realm
        self.requests = []

    @property
    def signed(self):
        return [r for r in self.requests if r[2] is not None]

    async def handle(self, request):
        self.requests.append((request.method, request.path_qs, request.headers.get("Authorization")))
        if request.path == "/shelly":
            return web.json_response(self.info)
        if self.info.get("gen", 1) >= 2:
            challenge = f'Digest qop="auth", realm="{self.realm}", nonce="1700000000", algorithm=SHA-256'
        else:
            challenge = 'Basic realm="shelly1"'
        return web.Response(status=401, headers={"WWW-Authenticate": challenge})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.origin = str(self.server.make_url("")).rstrip("/")
        return self

    async def __aexit__(self, *_exc):
        await self.server.close()
