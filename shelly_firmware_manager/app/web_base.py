"""Building blocks shared by the route handlers of the UI (web_ui and the web_* areas).

Handlers is the base class of every area: it holds the manager and the function that
runs work detached from the request (both given by web_ui.build_ui_app), and checks
the device ID of a URL. json_body, confirmed_body, unconfirmed, guarded and translated
turn bad input, missing confirmations and refused actions into HTTP answers, so a
handler never answers with the text of an unexpected error (that one goes to the
middleware: 500 without details, see web_ui.security). part_headers reads one part of
a file sent in parts (upload, store and backup import), send_export sends the file of
a prepared export (store and backup export).
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from manager import Manager
from manager_transfer import PART_MAX, TRANSFER_ID_RE
from shelly import ShellyError, parse_json

log = logging.getLogger("sfm.ui")

DEVICE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Answer of a file system error while storing (not_stored): the reason without a path
STORAGE_FAILED = "Could not be stored: {error} – details in the app log"
UPLOAD_CHUNK = 128 * 1024  # bytes read from a request body or a file per step
EXPORT_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")  # single-use token of a download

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


async def send_export(request: web.Request, build: Callable[[str], Awaitable[tuple[Path, str]]]) -> web.StreamResponse:
    """Download of a prepared export: build(token) writes the file of the single-use token
    of the URL and returns (path, download file name); an unknown token -> 404, a refused
    one -> 409. The temporary file is deleted after sending, also when the transfer breaks."""
    token = request.match_info["token"]
    if not EXPORT_TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound(text="Unknown export")
    try:
        path, filename = await build(token)
    except ShellyError as err:
        raise web.HTTPConflict(text=str(err)) from None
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
        with path.open("rb") as handle:
            while chunk := await asyncio.to_thread(handle.read, UPLOAD_CHUNK * 8):
                await response.write(chunk)
        await response.write_eof()
        return response
    finally:
        path.unlink(missing_ok=True)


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
