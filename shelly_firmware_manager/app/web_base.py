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
sent or the reason it failed. That status is memory only, never stored and never part of
the log; it holds a state and a short reason text (no secret, no path, no stack trace).
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from manager import Manager
from manager_transfer import PART_MAX, TRANSFER_ID_RE
from shelly import ShellyError, parse_json, same_secret

log = logging.getLogger("sfm.ui")

DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Answer of a file system error while storing (not_stored): the reason without a path
STORAGE_FAILED = "Could not be stored: {error} – details in the app log"
UPLOAD_CHUNK = 128 * 1024  # bytes read from a request body or a file per step
EXPORT_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")  # single-use token of a download

# States of a download as its status route answers them (DownloadStatus)
DOWNLOAD_WAITING = "waiting"  # prepared; the browser has not asked for the file yet
DOWNLOAD_BUILDING = "building"  # the file of an export is being written
DOWNLOAD_SENDING = "sending"  # the answer with the file has started
DOWNLOAD_DONE = "done"  # the last byte of the file is sent
DOWNLOAD_FAILED = "failed"  # refused or broken off; the message says why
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


class DownloadStatus:
    """State of the prepared downloads of one kind (store export, backup export, download of a
    backup) for the dialog that started each through a link (see the module text).

    An entry per token, compared with same_secret: the prepared download that waits for the
    browser (one at a time: as manager_core.Pending, preparing a new one drops the waiting one),
    the downloads that have started (building or sending; a new prepare leaves them) and the
    ends (done or failed), each kept STATUS_TTL_S seconds and at most STATUS_ENDED of them. Only
    the request that claims the waiting entry writes its states, so a refused second request
    with the same token never changes the state of the download that runs under it. A token
    without an entry – one of a replaced download, one never prepared, one whose entry has
    ended – answers "failed" with the expired text of its kind: the same reason its download is
    refused with, so the status route needs no state of its own for "unknown"."""

    def __init__(self, expired: str) -> None:
        """expired: the refusal of an expired download of this kind (the manager's text)."""
        self.expired = expired
        # token -> [state, message, time.monotonic() of its end or None while it is built or sent]
        self._entries: dict[str, list[Any]] = {}

    def prepared(self, token: str, ttl: float) -> None:
        """A new download was prepared under token (valid for ttl seconds): it waits for the
        browser; a download prepared before that has not started is dropped."""
        for key in [k for k, e in self._entries.items() if e[0] == DOWNLOAD_WAITING]:
            del self._entries[key]
        self._entries[token] = [DOWNLOAD_WAITING, "", time.monotonic() + ttl]

    def claim(self, token: str, state: str) -> bool:
        """The request for the download of token starts it: its waiting entry moves to state
        (building or sending). False for any other token or state (a second request with a used
        token): that request then writes no state."""
        entry = self._entry(token)
        if entry is None or entry[0] != DOWNLOAD_WAITING:
            return False
        entry[0], entry[1], entry[2] = state, "", None
        return True

    def update(self, token: str, state: str, message: str = "") -> None:
        """New state of the download of token, with the reason of a failure; only the request
        that claimed it calls this."""
        entry = self._entry(token)
        if entry is not None:
            ends = state not in (DOWNLOAD_BUILDING, DOWNLOAD_SENDING)
            entry[0], entry[1], entry[2] = state, message, time.monotonic() + STATUS_TTL_S if ends else None
            self._prune()

    def answer(self, token: str) -> dict[str, str]:
        """{"state", "message"} of the download of token (see the class text for other tokens)."""
        entry = self._entry(token)
        if entry is None:
            return {"state": DOWNLOAD_FAILED, "message": self.expired}
        return {"state": entry[0], "message": entry[1]}

    def _entry(self, token: str) -> list[Any] | None:
        """The entry of token, or None; entries whose time is up are dropped first."""
        self._prune()
        return next((e for k, e in self._entries.items() if same_secret(token, k)), None)

    def _prune(self) -> None:
        """Drop the entries whose time is up and the oldest ends beyond STATUS_ENDED."""
        now = time.monotonic()
        for key in [k for k, e in self._entries.items() if e[2] is not None and now >= e[2]]:
            del self._entries[key]
        ended = sorted((e[2], k) for k, e in self._entries.items() if e[0] in (DOWNLOAD_DONE, DOWNLOAD_FAILED))
        for _, key in ended[: max(0, len(ended) - STATUS_ENDED)]:
            del self._entries[key]


def status_answer(request: web.Request, status: DownloadStatus, unknown: str) -> web.Response:
    """Answer of a status route: {"state", "message"} of the download of the token of the URL
    (a token that does not have the form of one -> 404 with unknown, as its download route)."""
    token = request.match_info["token"]
    if not EXPORT_TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound(text=unknown)
    return web.json_response(status.answer(token))


async def send_export(
    request: web.Request, build: Callable[[str], Awaitable[tuple[Path, str]]], status: DownloadStatus
) -> web.StreamResponse:
    """Download of a prepared export: build(token) writes the file of the single-use token
    of the URL and returns (path, download file name); an unknown token -> 404, a refused
    one -> 409. The temporary file is deleted after sending, also when the transfer breaks.
    status follows the download the request claims (DownloadStatus.claim): building, sending,
    then done or failed with the reason (the refusal, TRANSFER_INTERRUPTED when the browser
    breaks the transfer off, else EXPORT_FAILED – that error itself goes to the middleware,
    which logs it)."""
    token = request.match_info["token"]
    if not EXPORT_TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound(text="Unknown export")
    claimed = status.claim(token, DOWNLOAD_BUILDING)
    end, reason = DOWNLOAD_FAILED, EXPORT_FAILED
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
            if claimed:
                status.update(token, DOWNLOAD_SENDING)
            with path.open("rb") as handle:
                while chunk := await asyncio.to_thread(handle.read, UPLOAD_CHUNK * 8):
                    await response.write(chunk)
            await response.write_eof()
            end, reason = DOWNLOAD_DONE, ""
        except ConnectionError:
            # The browser broke it off: ConnectionResetError, aiohttp's ClientConnectionResetError (a write
            # to the closed connection) or a plain ConnectionError("Connection lost") (the connection lost
            # while the write waited for room in the full send buffer).
            log.warning("Export download broken off by the browser")
            reason = TRANSFER_INTERRUPTED
        finally:
            path.unlink(missing_ok=True)
        return response
    except asyncio.CancelledError:
        # While the file is built or sent: a server that cancels the handler of a closed connection (the
        # browser went away) or the app's stop. Neither is an error of the export, and the middleware logs
        # no cancellation, so the reason is the broken transfer, not EXPORT_FAILED with its "see the app log".
        reason = TRANSFER_INTERRUPTED
        raise
    finally:
        if claimed:
            status.update(token, end, reason)


async def send_download(
    request: web.Request, response: web.Response, token: str, status: DownloadStatus | None
) -> web.Response:
    """Send response (a file held in memory) at once, so status can follow it (the status of
    the download the request claimed, None if it claimed none): done, or failed with
    TRANSFER_INTERRUPTED when the browser breaks it off. The response carries the security
    headers itself (it is sent before the middleware sees it)."""
    response.headers.update(SECURITY_HEADERS)
    end, reason = DOWNLOAD_FAILED, TRANSFER_INTERRUPTED  # also the end of a cancelled request
    try:
        await response.prepare(request)
        await response.write_eof()
        end, reason = DOWNLOAD_DONE, ""
    except ConnectionError:
        # The browser broke it off: ConnectionResetError, aiohttp's ClientConnectionResetError or a plain
        # ConnectionError("Connection lost") while the write waited for room in the full send buffer (a
        # cancellation ends the same way, without the warning).
        log.warning("Download broken off by the browser")
    finally:
        if status is not None:
            status.update(token, end, reason)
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
