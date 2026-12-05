"""Download server for the Shellys (port 8098, no authentication).

Deliberately minimal:
- Two routes: GET/HEAD /<sha256>.<zip|bin|gbl> and the address of the connection test,
  GET/HEAD /connection-test/<32 hex>. Everything else -> 404/405.
- Only a file currently provided for an update is served, and (by default)
  only to the IP address of the Shelly concerned.
- The test address answers only during a connection test the user started, only to
  the device chosen for it and only once; its answer is a short text, never a file.
- The path is checked against the strict file name regex instead of being built
  from user input -> no path traversal, no directory listing.
- No request body, no cookies, no redirects, no server banner.
- A GET of the device that installs the file, from its own address, that sent the
  whole file (200, or 206 up to the last byte) is recorded as a passed test of the
  download server (Installs.record_served). HEAD never counts; no request of its own.
"""

import asyncio
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import data_paths
from aiohttp import web
from aiohttp.abc import AbstractStreamWriter
from aiohttp.http_exceptions import HttpProcessingError
from aiohttp.typedefs import Handler
from manager import Manager
from shelly_cloud import FW_NAME_RE

log = logging.getLogger("sfm.download")

REJECT_WINDOW_S = 600  # one warning per client address and window (10 min)

REJECT_MAX_CLIENTS = 64  # client addresses tracked; more are counted as "other clients"

OTHER_CLIENTS = "other clients"

CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")  # Content-Range of a 206 answer

TEST_ANSWER = "Shelly Firmware Manager: connection test\n"  # body of the test address

# Warnings of RejectLog: first rejection of a client in a window, and the count of the others
DOWNLOAD_TEXTS = ("Download rejected: %s from %s", "%d more rejected download request(s) from %s since %s")
# The same for requests aiohttp's HTTP parser refuses (ParserErrorLog; on both servers)
INVALID_TEXTS = ("Invalid HTTP request rejected: %s from %s", "%d more invalid HTTP request(s) from %s since %s")
# The same for connections beyond a limit of ConnectionCap
CAP_TEXTS = ("Connection refused: %s from %s", "%d more refused connection(s) from %s since %s")

# Open connections to the download server (ConnectionCap), in all and per client address.
# A Shelly fetches its file over one connection; the limits leave room for the largest
# number of parallel installations (option max_parallel_installs, at most 20) with one
# more connection each (a retry while the previous connection is still open, the
# connection test) – also from one address, as Shellys behind a NAT router share it –
# while one LAN client cannot hold sockets without end.
MAX_CONNECTIONS = 128
MAX_CONNECTIONS_PER_CLIENT = 40


class RejectLog:
    """Limits the warnings for rejected requests, so a LAN client cannot fill the app
    log: per client address the first rejection of a window is logged, further ones
    are only counted and named in the next warning after the window. Bounded memory:
    at most REJECT_MAX_CLIENTS addresses, beyond that one shared counter."""

    def __init__(self, texts: tuple[str, str] = DOWNLOAD_TEXTS) -> None:
        """Start with no tracked client. texts: the two warnings (first rejection: name and
        address; after the window: count, address and start time of the window)."""
        self.first, self.more = texts
        self.clients: dict[str, list[float]] = {}  # address -> [window start (wall clock), suppressed]

    def rejected(self, name: str, client: str, now: float | None = None) -> None:
        """Record one rejected request; logs a warning at most once per window."""
        now = time.time() if now is None else now
        self._expire(now)
        key = client
        if key not in self.clients and len(self.clients) >= REJECT_MAX_CLIENTS:
            key = OTHER_CLIENTS
        entry = self.clients.get(key)
        if entry is not None and now - entry[0] < REJECT_WINDOW_S:
            entry[1] += 1
            return
        self.clients[key] = [now, 0]
        log.warning(self.first, name[:80], client)

    def _expire(self, now: float) -> None:
        """Drop the addresses whose window has ended; their suppressed count is
        logged once, so no rejection goes unmentioned."""
        for key, (start, count) in list(self.clients.items()):
            if now - start >= REJECT_WINDOW_S:
                del self.clients[key]
                if count:
                    since = time.strftime("%H:%M", time.localtime(start))
                    log.warning(self.more, count, key, since)


class ParserErrorLog(logging.Filter):
    """Filter of aiohttp's server log (both servers): a request that aiohttp's HTTP parser
    refuses (answered with 400 by aiohttp itself) would log an ERROR with a traceback for
    every request. Such a record is dropped and counted in a RejectLog instead: one warning
    per client address and window, naming the parser's error class. Other records pass."""

    def __init__(self) -> None:
        """Start with no counted client."""
        super().__init__()
        self.rejects = RejectLog(INVALID_TEXTS)

    def filter(self, record: logging.LogRecord) -> bool:
        """False for the record of a refused HTTP request (counted), True for any other."""
        error = record.exc_info[1] if record.exc_info else None
        if not isinstance(error, HttpProcessingError):
            return True
        args = record.args if isinstance(record.args, tuple) else ()
        client = str(args[0]) if args and args[0] else "?"
        self.rejects.rejected(type(error).__name__, client)
        return False


class ConnectionCap:
    """Limit of the open connections of one server, in all and per client address
    (asyncio protocol factory). A connection beyond a limit is closed as soon as it is made,
    before anything is read from it, and counted in a RejectLog (one warning per client
    address and window); every other connection is handed to aiohttp's handler."""

    def __init__(self, factory: Callable[[], asyncio.Protocol], total: int, per_client: int) -> None:
        """factory: aiohttp's protocol factory (the runner's server); total and per_client:
        the most open connections in all and of one client address."""
        self.factory = factory
        self.total = total
        self.per_client = per_client
        self.clients: dict[str, int] = {}  # client address -> open connections
        self.rejects = RejectLog(CAP_TEXTS)

    def __call__(self) -> asyncio.Protocol:
        """Protocol of a new connection."""
        return CappedConnection(self)

    def admit(self, client: str) -> bool:
        """Count a new connection of client, or log it and return False beyond a limit."""
        if sum(self.clients.values()) >= self.total:
            self.rejects.rejected(f"limit of {self.total} open connections reached", client)
            return False
        if self.clients.get(client, 0) >= self.per_client:
            self.rejects.rejected(f"limit of {self.per_client} open connections per address reached", client)
            return False
        self.clients[client] = self.clients.get(client, 0) + 1
        return True

    def release(self, client: str) -> None:
        """A counted connection of client was closed."""
        left = self.clients.get(client, 0) - 1
        if left > 0:
            self.clients[client] = left
        else:
            self.clients.pop(client, None)


class CappedConnection(asyncio.Protocol):
    """One connection behind a ConnectionCap: admitted when it is made (its client address
    is known only then, and asyncio calls connection_made one connection at a time, so the
    count is exact), then every event goes to a handler of aiohttp; a refused connection is
    aborted and never reaches aiohttp."""

    def __init__(self, cap: ConnectionCap) -> None:
        """Connection of cap, not made yet."""
        self.cap = cap
        self.client = "?"
        self.inner: asyncio.Protocol | None = None  # aiohttp's handler while the connection is admitted

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Admit the connection and hand it to aiohttp, or abort it beyond a limit."""
        peer = transport.get_extra_info("peername")
        self.client = str(peer[0]) if isinstance(peer, tuple) and peer else "?"
        if not self.cap.admit(self.client):
            cast(asyncio.Transport, transport).abort()  # a TCP connection: closed at once, nothing sent
            return
        self.inner = self.cap.factory()
        self.inner.connection_made(transport)

    def data_received(self, data: bytes) -> None:
        """Received bytes go to aiohttp."""
        if self.inner is not None:
            self.inner.data_received(data)

    def eof_received(self) -> bool | None:
        """The client ended its sending side: aiohttp decides (None: close the connection)."""
        return self.inner.eof_received() if self.inner is not None else None

    def pause_writing(self) -> None:
        """Flow control of the transport goes to aiohttp."""
        if self.inner is not None:
            self.inner.pause_writing()

    def resume_writing(self) -> None:
        """Flow control of the transport goes to aiohttp."""
        if self.inner is not None:
            self.inner.resume_writing()

    def connection_lost(self, exc: Exception | None) -> None:
        """Free the place of an admitted connection and tell aiohttp."""
        inner, self.inner = self.inner, None
        if inner is not None:
            self.cap.release(self.client)
            inner.connection_lost(exc)


class CappedSite(web.BaseSite):
    """TCP site on all interfaces of the container whose connections pass a ConnectionCap
    (MAX_CONNECTIONS, MAX_CONNECTIONS_PER_CLIENT): the download server is reachable from the
    whole LAN without authentication. The runner stops it like any other site."""

    def __init__(self, runner: web.BaseRunner, port: int) -> None:
        """Site of runner (set up) on port (0: any free port)."""
        super().__init__(runner)
        server = runner.server
        if server is None:  # BaseSite has refused this already
            raise RuntimeError("Call runner.setup() before making a site")
        self.port = port
        self.cap = ConnectionCap(server, MAX_CONNECTIONS, MAX_CONNECTIONS_PER_CLIENT)

    @property
    def name(self) -> str:
        """Address of the site."""
        return f"http://0.0.0.0:{self.port}"

    async def start(self) -> None:
        """Listen on all interfaces (required in the container; access is checked per request)."""
        await super().start()
        self._server = await asyncio.get_running_loop().create_server(
            self.cap, "0.0.0.0", self.port  # nosec B104  # noqa: S104
        )


HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def sent_whole_file(response: web.StreamResponse) -> bool:
    """Did a prepared file answer send the file up to its last byte? 200, or 206 whose
    range ends at the last byte; any other status (304, 412, 416, …) does not."""
    if response.status == 200:
        return True
    if response.status != 206:
        return False
    match = CONTENT_RANGE_RE.fullmatch(response.headers.get("Content-Range", ""))
    return match is not None and int(match.group(2)) == int(match.group(3)) - 1


class CountedFile(web.FileResponse):
    """A file answer that calls on_complete once the whole file was sent (sent_whole_file);
    a client that closes the connection first raises out of prepare and is never counted.
    Sent by aiohttp after the handler and its middleware returned, so the security headers
    of harden() are part of it."""

    def __init__(self, path: Path, headers: dict[str, str], on_complete: Callable[[], None]) -> None:
        """File answer for path with its headers and the call after a complete transfer."""
        super().__init__(path, headers=headers)
        self._on_complete = on_complete

    async def prepare(self, request: web.BaseRequest) -> AbstractStreamWriter | None:
        """Send headers and file, end the answer, then report a complete transfer."""
        writer = await super().prepare(request)
        await self.write_eof()
        if sent_whole_file(self):
            self._on_complete()
        return writer


async def strip_server_header(_request: web.Request, response: web.StreamResponse) -> None:
    """aiohttp adds the Server header only when sending – remove it here."""
    response.headers.pop("Server", None)


def build_download_app(mgr: Manager) -> web.Application:
    """aiohttp application of the download server (one read-only route)."""
    rejects = RejectLog()

    async def firmware(request: web.Request) -> web.StreamResponse:
        """Serve a provided firmware file to the Shelly it is meant for."""
        name = request.match_info["name"]
        client = request.remote or "?"
        if not FW_NAME_RE.fullmatch(name) or not mgr.may_download(name, client):
            rejects.rejected(name, client)
            raise web.HTTPNotFound
        path = data_paths.FW_DIR / name
        if not path.is_file() or path.is_symlink():
            raise web.HTTPNotFound
        headers = {  # security headers are set by harden()
            "Content-Type": "application/octet-stream",
            "Content-Disposition": f'attachment; filename="{name}"',
        }
        if request.method != "GET":  # HEAD: no transfer, not counted
            return web.FileResponse(path, headers=headers)
        mgr.record_download(name, client)  # the transfer starts now (diagnosis per device)
        log.info("Download %s to %s", name, client)
        installer = mgr.download_owner(name, client)  # taken now: the installation may end during the transfer
        if installer is None:
            return web.FileResponse(path, headers=headers)

        def complete() -> None:
            """The whole file went out to the installing device."""
            mgr.record_served(installer, name)
            log.info("Download %s to %s complete", name, client)

        return CountedFile(path, headers, complete)

    async def connection_test(request: web.Request) -> web.StreamResponse:
        """Answer the device of a running connection test (see Installs.run_connection_test)."""
        token = request.match_info["token"]
        client = request.remote or "?"
        if not mgr.test_fetched(token, client, request.method == "GET"):
            rejects.rejected("connection-test", client)
            raise web.HTTPNotFound
        return web.Response(text=TEST_ANSWER, content_type="text/plain")

    @web.middleware
    async def harden(request: web.Request, handler: Handler) -> web.StreamResponse:
        """Security headers for every response, errors included."""
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            exc.headers.update(HEADERS)
            raise
        response.headers.update(HEADERS)
        return response

    # client_max_size=1: requests with a body are rejected immediately
    app = web.Application(middlewares=[harden], client_max_size=1)
    app.on_response_prepare.append(strip_server_header)
    # add_get registers HEAD as well
    app.router.add_get(r"/{name:[0-9a-f]{64}\.(?:zip|bin|gbl)}", firmware)
    app.router.add_get(r"/connection-test/{token:[0-9a-f]{32}}", connection_test)
    return app
