"""Building blocks shared by the route handlers of the UI (web_ui and the web_* areas).

Handlers is the base class of every area: it holds the manager and the function that
runs work detached from the request (both given by web_ui.build_ui_app), and checks
the device ID of a URL. json_body, confirmed_body, unconfirmed, guarded and translated
turn bad input, missing confirmations and refused actions into HTTP answers, so a
handler never answers with the text of an unexpected error (that one goes to the
middleware: 500 without details, see web_ui.security). part_headers reads one part of
a file sent in parts (upload, store and backup import), send_export sends the file of
a prepared export (store and backup export).

A download through a link cannot show the answer of the server, so its dialog asks the
status route of its token instead (DownloadStatus, status_answer): preparing, sending,
sent, broken off (another request of the link may follow) or the reason it failed. That
status is memory only, never stored and never part of the log; it holds a state and a short
reason text (no secret, no path, no stack trace). The token of such a download serves up to
manager_core.DOWNLOAD_REQUESTS requests until manager_core.DOWNLOAD_GRACE_S after one of them
sent the file completely: the Home Assistant app on Android reads the start of the answer, breaks
it off and asks for the link again through the download manager of the system (and Home
Assistant's Ingress proxy reads a small answer completely, so that broken request counts as sent).
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import aiohttp
import manager_core
from aiohttp import web
from manager import Manager
from manager_core import DOWNLOAD_REQUESTS
from manager_transfer import PART_MAX, TRANSFER_ID_RE
from shelly import ShellyError, parse_json, same_secret

log = logging.getLogger("sfm.ui")

DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Answer of a file system error while storing (not_stored): the reason without a path
STORAGE_FAILED = "Could not be stored: {error} – details in the app log"
UPLOAD_CHUNK = 128 * 1024  # bytes read from a request body or a file per step
EXPORT_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")  # token of a download through a link

# States of a download as its status route answers them (DownloadStatus)
DOWNLOAD_WAITING = "waiting"  # prepared; the browser has not asked for the file yet
DOWNLOAD_BUILDING = "building"  # the file of an export is being written
DOWNLOAD_SENDING = "sending"  # the answer with the file has started
DOWNLOAD_DONE = "done"  # the last byte of the file is sent
# A request was broken off and the token can still serve another one (the dialog waits for it a
# few seconds, then shows the message, TRANSFER_INTERRUPTED)
DOWNLOAD_INTERRUPTED = "interrupted"
DOWNLOAD_FAILED = "failed"  # refused, failed or broken off with the token used up; the message says why
STATUS_TTL_S = 120  # seconds the end of a download (done or failed) stays answerable
STATUS_ENDED = 4  # ends of downloads of one kind kept at most (the oldest is dropped first)
# Reasons of a failed download (status route): an error no code path expects (details in the
# app log, see web_ui.security), and a transfer the browser broke off while it was sent
EXPORT_FAILED = "Export failed – see the app log"
TRANSFER_INTERRUPTED = "Transfer interrupted"

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

Background = Callable[[Coroutine[Any, Any, Any]], None]  # runs a coroutine detached from the request
Errors = tuple[type[Exception], ...]


async def json_body(request: web.Request) -> dict[str, Any]:
    """Request body as JSON object; anything else -> 400 (also a value nested too
    deeply and an unknown charset in the Content-Type)."""
    try:
        body = parse_json(await request.text())
    except (ValueError, LookupError):
        raise web.HTTPBadRequest(text="Invalid JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="JSON object expected")
    return body


def not_stored(err: OSError, what: str) -> web.HTTPConflict:
    """409 answer of a file system error while files below /data are written (e.g. a full
    disk): the answer names the reason only (STORAGE_FAILED), never a path; the whole error
    goes to the log. what: the step, for the log line."""
    log.error("%s: %s", what, err)
    return web.HTTPConflict(text=STORAGE_FAILED.format(error=err.strerror or type(err).__name__))


def unconfirmed() -> web.HTTPBadRequest:
    """400 answer of a write without one of its confirmation flags (or with a flag that
    does not match, such as the SHA-256 of an approved update)."""
    return web.HTTPBadRequest(text="Confirmation incomplete")


async def confirmed_body(request: web.Request) -> dict[str, Any]:
    """JSON body of a write that needs {"confirm": true} (see json_body); without it -> 400
    (see unconfirmed). A handler checks the IDs of its URL before it reads the body."""
    body = await json_body(request)
    if body.get("confirm") is not True:
        raise unconfirmed()
    return body


async def guarded[T](coro: Awaitable[T]) -> T:
    """Run a request to a Shelly/the Supervisor and translate errors into HTTP answers."""
    try:
        return await coro
    except ValueError as err:  # invalid input
        raise web.HTTPBadRequest(text=str(err)) from None
    except ShellyError as err:  # state does not allow it or device refused
        raise web.HTTPConflict(text=str(err)) from None
    except aiohttp.ClientResponseError as err:  # device answered with an HTTP error
        raise web.HTTPConflict(text=f"Shelly rejected the request (HTTP {err.status})") from None
    except (TimeoutError, aiohttp.ClientError) as err:
        raise web.HTTPBadGateway(text=f"Shelly not reachable: {err or type(err).__name__}") from None


def translated[T](call: Callable[[], T], bad: Errors = (ValueError,), conflict: Errors = (ShellyError,)) -> T:
    """Run a synchronous manager call and translate its expected errors with their text:
    bad (invalid input, default ValueError) -> 400, conflict (the state does not allow
    it, default ShellyError) -> 409. Pass () for a kind the call does not raise; any
    other error is left to the middleware."""
    try:
        return call()
    except bad as err:
        raise web.HTTPBadRequest(text=str(err)) from None
    except conflict as err:
        raise web.HTTPConflict(text=str(err)) from None


def part_headers(request: web.Request, limit: int, too_large: str) -> tuple[int, int, int, str | None]:
    """Length, total size, offset and transfer ID of one part of a file sent in
    parts (headers X-Upload-Total, X-Upload-Offset, X-Upload-Transfer; without
    them the body is the whole file). Home Assistant Ingress refuses bodies above
    16 MiB, so the UI sends larger files in parts of at most PART_MAX."""
    length = request.content_length
    if length is None:
        raise web.HTTPLengthRequired(text="Content-Length required")
    try:
        total = int(request.headers.get("X-Upload-Total", length))
        offset = int(request.headers.get("X-Upload-Offset", 0))
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid part of the file transfer") from None
    transfer = request.headers.get("X-Upload-Transfer")
    if transfer is not None and not TRANSFER_ID_RE.fullmatch(transfer):
        raise web.HTTPBadRequest(text="Invalid part of the file transfer")
    if total > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=total, text=too_large)
    if length > PART_MAX:
        raise web.HTTPRequestEntityTooLarge(
            max_size=PART_MAX, actual_size=length, text="Part of the file transfer too large"
        )
    return length, total, offset, transfer


class _Download:
    """One prepared download of a DownloadStatus: the requests of its token and how they ended."""

    def __init__(self, ttl: float) -> None:
        """Prepared now, its token valid for ttl seconds; no request yet."""
        self.valid_until = time.monotonic() + ttl  # end of the time of the token (manager_core.Pending)
        self.requests = 0  # requests that claimed it (at most DOWNLOAD_REQUESTS)
        self.running: dict[int, str] = {}  # ticket -> building or sending, of each request that runs
        self.done = False  # a request sent the file completely (the end stays done whatever follows)
        self.interrupted = False  # the last request that ended was broken off by the browser
        self.message = ""  # the reason of the last request that ended without the file sent
        self.until: float | None = self.valid_until  # when the entry is dropped; None while a request runs

    def usable(self, now: float) -> bool:
        """The token can serve another request: requests left and its time not up (shortened to
        manager_core.DOWNLOAD_GRACE_S once the file was sent completely, see update)."""
        return self.requests < DOWNLOAD_REQUESTS and now < self.valid_until

    def state(self, now: float) -> tuple[str, str]:
        """(state, message) of the download as a whole: done once a request sent the file (also while
        or after a request of its remaining time runs or ends otherwise), else
        building / sending while a request runs, waiting before the first, interrupted after a
        request broken off while the token can serve another one, else failed with the reason of
        the last request (TRANSFER_INTERRUPTED once the token is used up or its time is up)."""
        if self.done:
            return DOWNLOAD_DONE, ""
        if self.running:
            return DOWNLOAD_SENDING if DOWNLOAD_SENDING in self.running.values() else DOWNLOAD_BUILDING, ""
        if not self.requests:
            return DOWNLOAD_WAITING, ""
        if self.interrupted and self.usable(now):
            return DOWNLOAD_INTERRUPTED, self.message
        return DOWNLOAD_FAILED, self.message


class DownloadStatus:
    """State of the prepared downloads of one kind (store export, backup export, download of a
    backup) for the dialog that started each through a link (see the module text).

    An entry per token, compared with same_secret: the prepared download that waits for the
    browser or for another request after one was broken off (one at a time: as
    manager_core.Pending, preparing a new one drops it), the downloads with a request that runs
    (a new prepare leaves them, but they take no further request: their token is gone) and the
    ends (done or failed), each kept STATUS_TTL_S seconds and at most STATUS_ENDED of them. A
    request claims a ticket while its token can serve one (as many as manager_core.Pending.use
    serves: DOWNLOAD_REQUESTS within its time, for manager_core.DOWNLOAD_GRACE_S more at most once
    the file was sent completely) and writes the states of that ticket only; a refused request – no
    ticket – never changes the state of the requests that run under its token. A token without an
    entry – one of a replaced download, one never prepared, one whose entry has ended – answers
    "failed" with the expired text of its kind: the same reason its download is refused with, so the
    status route needs no state of its own for "unknown"."""

    def __init__(self, expired: str) -> None:
        """expired: the refusal of an expired download of this kind (the manager's text)."""
        self.expired = expired
        self._entries: dict[str, _Download] = {}  # token -> its download
        self._tickets = 0  # the last ticket handed out (see claim)

    def prepared(self, token: str, ttl: float) -> None:
        """A new download was prepared under token (valid for ttl seconds): it waits for the
        browser. A download prepared before is dropped unless a request of it runs or it has
        ended; one that runs takes no further request (manager_core.Pending dropped its token)."""
        now = time.monotonic()
        for key, entry in list(self._entries.items()):
            state = entry.state(now)[0]
            if state in (DOWNLOAD_WAITING, DOWNLOAD_INTERRUPTED):
                del self._entries[key]
            else:
                entry.valid_until = min(entry.valid_until, now)
        self._entries[token] = _Download(ttl)

    def claim(self, token: str, state: str) -> int | None:
        """A request for the download of token starts with state (building or sending): its
        ticket for update, or None if the token serves no further request (another token, one
        used up, sent completely more than manager_core.DOWNLOAD_GRACE_S before or whose time is
        up) – that request then writes no state."""
        entry = self._entry(token)
        if entry is None or not entry.usable(time.monotonic()):
            return None
        self._tickets += 1
        entry.requests += 1
        entry.running[self._tickets] = state
        entry.until = None
        return self._tickets

    def update(self, token: str, ticket: int, state: str, message: str = "") -> None:
        """New state of the request of ticket for the download of token: building or sending,
        else its end – done, interrupted (broken off by the browser: TRANSFER_INTERRUPTED) or
        failed with the reason (a download that was sent stays done). Only the request that claimed
        the ticket calls this."""
        entry = self._entry(token)
        if entry is None or ticket not in entry.running:
            return
        if state in (DOWNLOAD_BUILDING, DOWNLOAD_SENDING):
            entry.running[ticket] = state
            return
        del entry.running[ticket]
        now = time.monotonic()
        if state == DOWNLOAD_DONE:
            if not entry.done:  # the token serves its remaining requests a short time more (Pending.sent)
                entry.valid_until = min(entry.valid_until, now + manager_core.DOWNLOAD_GRACE_S)
            entry.done = True
        else:
            entry.interrupted = state == DOWNLOAD_INTERRUPTED
            entry.message = TRANSFER_INTERRUPTED if entry.interrupted else message
        if not entry.running:
            waits = entry.state(now)[0] == DOWNLOAD_INTERRUPTED  # until its time is up, then as an end
            entry.until = (max(now, entry.valid_until) if waits else now) + STATUS_TTL_S
        self._prune()

    def usable(self, token: str) -> bool:
        """The token can serve another request of its download (see _Download.usable); False for a
        token without an entry."""
        entry = self._entry(token)
        return entry is not None and entry.usable(time.monotonic())

    def answer(self, token: str) -> dict[str, str]:
        """{"state", "message"} of the download of token (see the class text for other tokens)."""
        entry = self._entry(token)
        if entry is None:
            return {"state": DOWNLOAD_FAILED, "message": self.expired}
        state, message = entry.state(time.monotonic())
        return {"state": state, "message": message}

    def _entry(self, token: str) -> _Download | None:
        """The entry of token, or None; entries whose time is up are dropped first."""
        self._prune()
        return next((e for k, e in self._entries.items() if same_secret(token, k)), None)

    def _prune(self) -> None:
        """Drop the entries whose time is up and the oldest ends beyond STATUS_ENDED."""
        now = time.monotonic()
        for key in [k for k, e in self._entries.items() if e.until is not None and now >= e.until]:
            del self._entries[key]
        ended = sorted(
            (e.until, k)
            for k, e in self._entries.items()
            if e.until is not None and e.state(now)[0] in (DOWNLOAD_DONE, DOWNLOAD_FAILED)
        )
        for _, key in ended[: max(0, len(ended) - STATUS_ENDED)]:
            del self._entries[key]


def _log_broken_off(text: str, status: DownloadStatus, token: str) -> None:
    """Log text for a request of token that the browser broke off, after status took its end: info
    while the token serves another request (the browser or its download manager asks again, the
    normal way of the Home Assistant app on Android), else a warning (the last request broke off)."""
    log.log(logging.INFO if status.usable(token) else logging.WARNING, text)


def status_answer(request: web.Request, status: DownloadStatus, unknown: str) -> web.Response:
    """Answer of a status route: {"state", "message"} of the download of the token of the URL
    (a token that does not have the form of one -> 404 with unknown, as its download route)."""
    token = request.match_info["token"]
    if not EXPORT_TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound(text=unknown)
    return web.json_response(status.answer(token))


async def send_export(
    request: web.Request,
    build: Callable[[str], Awaitable[tuple[Path, str]]],
    sent: Callable[[str], None],
    status: DownloadStatus,
) -> web.StreamResponse:
    """Download of a prepared export: build(token) writes the file of the token of the URL for
    this request and returns (path, download file name); an unknown token -> 404, a refused one
    -> 409. Every request writes its own file (as many as the token serves, see
    manager_core.Pending.use); sent(token) uses the token up once its file was sent completely.
    The temporary file is deleted after sending, also when the transfer breaks. status follows
    the request with the ticket it claims (DownloadStatus.claim): building, sending, then done,
    interrupted when the browser breaks the transfer off, or failed with the reason (the refusal,
    else EXPORT_FAILED – that error itself goes to the middleware, which logs it)."""
    token = request.match_info["token"]
    if not EXPORT_TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound(text="Unknown export")
    ticket = status.claim(token, DOWNLOAD_BUILDING)
    end, reason = DOWNLOAD_FAILED, EXPORT_FAILED
    broken = False  # the browser broke the transfer off (a cancellation is not logged)
    try:
        try:
            path, filename = await build(token)
        except ShellyError as err:
            reason = str(err)
            raise web.HTTPConflict(text=reason) from None
        try:
            response = web.StreamResponse(
                headers={
                    "Content-Type": "application/zip",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Content-Length": str(path.stat().st_size),
                    **SECURITY_HEADERS,
                }
            )
            await response.prepare(request)
            if ticket is not None:
                status.update(token, ticket, DOWNLOAD_SENDING)
            with path.open("rb") as handle:
                while chunk := await asyncio.to_thread(handle.read, UPLOAD_CHUNK * 8):
                    await response.write(chunk)
            await response.write_eof()
            sent(token)
            end, reason = DOWNLOAD_DONE, ""
        except ConnectionError:
            # The browser broke it off: ConnectionResetError, aiohttp's ClientConnectionResetError (a write
            # to the closed connection) or a plain ConnectionError("Connection lost") (the connection lost
            # while the write waited for room in the full send buffer); logged once status has its end.
            end = DOWNLOAD_INTERRUPTED
            broken = True
        finally:
            path.unlink(missing_ok=True)
        return response
    except asyncio.CancelledError:
        # While the file is built or sent: a server that cancels the handler of a closed connection (the
        # browser went away) or the app's stop. Neither is an error of the export, and the middleware logs
        # no cancellation, so the end is the broken transfer, not EXPORT_FAILED with its "see the app log".
        end = DOWNLOAD_INTERRUPTED
        raise
    finally:
        if ticket is not None:
            status.update(token, ticket, end, reason)
        if broken:
            _log_broken_off("Export download broken off by the browser", status, token)


async def send_download(
    request: web.Request,
    response: web.Response,
    token: str,
    sent: Callable[[str], None],
    status: DownloadStatus,
    ticket: int | None,
) -> web.Response:
    """Send response (a file held in memory) at once, so status can follow the request of ticket
    (the one it claimed, None if it claimed none): done – sent(token) then uses the token up –,
    or interrupted when the browser breaks it off. The response carries the security headers
    itself (it is sent before the middleware sees it)."""
    response.headers.update(SECURITY_HEADERS)
    end = DOWNLOAD_INTERRUPTED  # also the end of a cancelled request
    broken = False  # the browser broke the transfer off (a cancellation is not logged)
    try:
        await response.prepare(request)
        await response.write_eof()
        sent(token)
        end = DOWNLOAD_DONE
    except ConnectionError:
        # The browser broke it off: ConnectionResetError, aiohttp's ClientConnectionResetError or a plain
        # ConnectionError("Connection lost") while the write waited for room in the full send buffer (a
        # cancellation ends the same way, without the log line); logged once status has its end.
        broken = True
    finally:
        if ticket is not None:
            status.update(token, ticket, end)
        if broken:
            _log_broken_off("Download broken off by the browser", status, token)
    return response


class Handlers:
    """Base of the route handlers of one area of the UI."""

    def __init__(self, mgr: Manager, background: Background) -> None:
        """mgr: the manager; background: runs a coroutine detached from the request
        (cancelled when the app stops, see web_ui.build_ui_app)."""
        self.mgr = mgr
        self.background = background

    def device_id_from(self, request: web.Request) -> str:
        """Validated HA device ID from the URL; unknown IDs -> 404."""
        device_id = request.match_info["id"]
        if not DEVICE_ID_RE.fullmatch(device_id) or device_id not in self.mgr.devices:
            raise web.HTTPNotFound(text="Unknown device")
        return device_id
