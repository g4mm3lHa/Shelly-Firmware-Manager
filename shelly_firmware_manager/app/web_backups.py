"""Routes of the Backups tab and the backup dialogs of a device: list, back up now,
keep, delete, restore (preview, then the chosen parts), download as a file sealed with
a new password, import of such a file; the export and import of every backup as one
sealed ZIP file (backup store, "Backup store" in the settings): the export password is
returned once and kept nowhere, the import arrives in parts like the store import (see
web_firmware) and is checked completely before anything is stored.

The settings inside a backup leave the app only as such an encrypted file and as the
list of differences of the restore dialog (no password fields: they are no part of a
backup; a secret written into a script or a webhook or action URL is, see shelly_backup).

The key of a device backup (native) leaves the app only in three answers, each a POST with
the CSRF token and "Cache-Control: no-store" (as every answer): after a run whose keys are
not stored (/api/backups/run/keys; again on request until the result dialog confirms them as
saved with /api/backups/run/clear), on "Show key" while they are stored
(/api/backups/{bid}/key) and on "Show stored keys" of the backup export (/api/backups/keys,
every stored key). The key is never logged; the restore takes it in its request. A backup export never carries a key.

Default configuration of a device: set or replace it (in the background, progress in the
state), remove it, forget the shown result. Its password reaches the app only in the
request of the dialog (POST with the CSRF token, no answer carries it, "Cache-Control:
no-store"); it goes to the device and, while passwords are stored, into the encrypted file.
"""

from aiohttp import web
from backup_store import ID_RE as BACKUP_ID_RE
from backup_store import KIND_NATIVE
from events import user_from
from manager import Manager
from manager_backups import DOWNLOAD_EXPIRED
from manager_transfer import EXPORT_EXPIRED
from shelly import ShellyError
from web_base import (
    DOWNLOAD_FAILED,
    DOWNLOAD_SENDING,
    EXPORT_TOKEN_RE,
    UPLOAD_CHUNK,
    Background,
    DownloadStatus,
    Handlers,
    confirmed_body,
    guarded,
    json_body,
    not_stored,
    part_headers,
    send_download,
    send_export,
    status_answer,
    translated,
    unconfirmed,
)


class BackupRoutes(Handlers):
    """Handlers of the Backups tab, the backup dialogs and the backup export/import."""

    def __init__(self, mgr: Manager, background: Background, app_version: str) -> None:
        """app_version: written into backup exports."""
        super().__init__(mgr, background)
        self.app_version = app_version
        self.export_status = DownloadStatus(EXPORT_EXPIRED)  # the download of the prepared backup export
        self.download_status = DownloadStatus(DOWNLOAD_EXPIRED)  # the prepared download of one backup

    def backup_id_from(self, request: web.Request) -> str:
        """Validated ID of a stored backup from the URL; unknown IDs -> 404."""
        backup_id = request.match_info["bid"]
        if not BACKUP_ID_RE.fullmatch(backup_id) or self.mgr.backups.get(backup_id) is None:
            raise web.HTTPNotFound(text="Unknown backup")
        return backup_id

    async def backups_list(self, _request: web.Request) -> web.StreamResponse:
        """Every device with its stored backups (Backups tab, "Backups" dialog of a
        device) – the lists only, never the settings inside a backup."""
        return web.json_response(self.mgr.backups_view())

    async def backup_device(self, request: web.Request) -> web.StreamResponse:
        """"Back up now" for one device: reads its settings and stores them."""
        device_id = self.device_id_from(request)
        await json_body(request)
        return web.json_response({"backup": await guarded(self.mgr.backup_now(device_id, user_from(request.headers)))})

    async def after_update_seen(self, request: web.Request) -> web.StreamResponse:
        """"Seen" in the comparison after an update of a device (see Backups.after_update_seen)."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        if not self.mgr.after_update_seen(device_id):
            raise web.HTTPConflict(text="This device has no comparison after an update (anymore)")
        return web.json_response({"seen": True})

    async def backups_run(self, request: web.Request) -> web.StreamResponse:
        """Run for several devices: "Back up now" ({"devices": "all" or [IDs], "type": "app" or
        "native"}; a device backup of one device is such a run too; "native" restarts the
        devices and needs {"confirm": true}) or the button "Set default
        config" (type "default_config"): runs in the background, progress and result per device
        are part of the state. A run of default configurations takes [IDs] only, "acknowledged":
        true and "password" while a chosen device has none; the password stays in memory until
        the run ends and no answer carries it ("Cache-Control: no-store" on every answer, also
        the refusals: 400/409)."""
        body = await json_body(request)
        devices, kind = body.get("devices"), body.get("type", "app")
        password, acknowledged = body.get("password"), body.get("acknowledged")
        if kind == KIND_NATIVE and body.get("confirm") is not True:
            raise unconfirmed()
        ids = translated(
            lambda: self.mgr.reserve_backup_run(devices, kind, password=password, acknowledged=acknowledged)
        )  # synchronous: a second request gets 409
        self.background(self.mgr.run_backups(ids, user_from(request.headers)))
        return web.json_response({"started": True, "total": len(ids)}, headers={"Cache-Control": "no-store"})

    async def backups_run_clear(self, request: web.Request) -> web.StreamResponse:
        """The dialog showed the result of the finished run ({"keys_saved": true} once the
        keys of its device backups were confirmed as saved; without it waiting keys stay: 409)."""
        body = await json_body(request)
        translated(lambda: self.mgr.clear_backup_run(body.get("keys_saved")))
        return web.json_response({"ok": True})

    async def backups_run_keys(self, request: web.Request) -> web.StreamResponse:
        """The keys of the device backups of the finished run (keys not stored): in memory
        until the result dialog confirms them as saved, fetched again on request."""
        await json_body(request)
        keys = translated(self.mgr.take_run_keys)
        return web.json_response({"keys": keys}, headers={"Cache-Control": "no-store"})

    async def backup_key(self, request: web.Request) -> web.StreamResponse:
        """"Show key" of a device backup while the keys are stored in this app."""
        backup_id = self.backup_id_from(request)
        await json_body(request)
        key = translated(lambda: self.mgr.show_backup_key(backup_id, user_from(request.headers)))
        return web.json_response({"key": key}, headers={"Cache-Control": "no-store"})

    async def backup_keys(self, request: web.Request) -> web.StreamResponse:
        """"Show stored keys" of the backup export: every stored key of a device backup in the
        store with its device and date (empty while keys are not stored)."""
        await json_body(request)
        keys = translated(lambda: self.mgr.stored_backup_keys(user_from(request.headers)))
        return web.json_response({"keys": keys}, headers={"Cache-Control": "no-store"})

    async def default_config_set(self, request: web.Request) -> web.StreamResponse:
        """Set the current setup as the default configuration of a device or replace it
        ({"confirm": true, "acknowledged": true, "password" unless it is stored, "client": the
        random ID of the browser, which alone opens the result by itself}): runs in the
        background (the device restarts), progress and result are part of the state."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        user = user_from(request.headers)
        password, acknowledged, client = body.get("password"), body.get("acknowledged"), body.get("client")
        translated(
            lambda: self.mgr.reserve_default_config(device_id, password, acknowledged, user, client)
        )  # synchronous: a second request gets 409
        self.background(self.mgr.run_default_config())
        return web.json_response({"started": True}, headers={"Cache-Control": "no-store"})

    async def default_config_remove(self, request: web.Request) -> web.StreamResponse:
        """Remove the default configuration of a device ({"confirm": true, "password" unless
        it is stored}; no restart). Returns its new status."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        user = user_from(request.headers)
        view = await guarded(self.mgr.remove_default_config(device_id, body.get("password"), user))
        return web.json_response({"default_config": view}, headers={"Cache-Control": "no-store"})

    async def default_config_clear(self, request: web.Request) -> web.StreamResponse:
        """The dialog showed the result of the finished default configuration."""
        await json_body(request)
        self.mgr.clear_default_config_job()
        return web.json_response({"ok": True})

    async def backup_keep(self, request: web.Request) -> web.StreamResponse:
        """Mark a backup as kept or take the mark off ({"kept": true/false})."""
        backup_id = self.backup_id_from(request)
        kept = (await json_body(request)).get("kept")
        entry = translated(lambda: self.mgr.keep_backup(backup_id, kept), conflict=())
        return web.json_response({"backup": entry})

    async def backup_delete(self, request: web.Request) -> web.StreamResponse:
        """Delete one backup. Needs {"confirm": true}."""
        backup_id = self.backup_id_from(request)
        confirm = (await json_body(request)).get("confirm")
        translated(lambda: self.mgr.delete_backup(backup_id, confirm, user_from(request.headers)))
        return web.json_response({"deleted": True})

    async def backup_preview(self, request: web.Request) -> web.StreamResponse:
        """Step 1 of a restore: read the device and list what restoring would change
        ({"target": device ID} – a device backup may go to another listed device of its model)."""
        backup_id = self.backup_id_from(request)
        body = await json_body(request)
        return web.json_response(await guarded(self.mgr.preview_restore(backup_id, body.get("target"))))

    async def backup_restore(self, request: web.Request) -> web.StreamResponse:
        """Step 2: restore the chosen parts in the background ({"parts": [...],
        "confirm": true, and "network_acknowledged": true for the network settings; a
        device backup: "erase_acknowledged": true, "key" unless it is stored and "target",
        the device to restore to); progress and result are part of the state."""
        backup_id = self.backup_id_from(request)
        body = await confirmed_body(request)
        user = user_from(request.headers)
        translated(
            lambda: self.mgr.reserve_restore(
                backup_id, body.get("parts"), body.get("network_acknowledged"), user, body.get("key"),
                body.get("erase_acknowledged"), body.get("target"),
            )
        )  # synchronous: a second request gets 409
        self.background(self.mgr.run_restore())
        return web.json_response({"started": True})

    async def restore_clear(self, request: web.Request) -> web.StreamResponse:
        """The dialog showed the result of the finished restore."""
        await json_body(request)
        self.mgr.clear_restore()
        return web.json_response({"ok": True})

    async def backup_download(self, request: web.Request) -> web.StreamResponse:
        """Step 1 of a download: generate the password of the file (returned once)
        and the token of the download, valid until manager_core.DOWNLOAD_GRACE_S after the file
        was sent completely once (a device backup: its archive, no password)."""
        backup_id = self.backup_id_from(request)
        await json_body(request)
        prepared = await guarded(self.mgr.prepare_backup_download(backup_id, user_from(request.headers)))
        self.download_status.prepared(prepared["token"], prepared["expires_in"])
        return web.json_response(prepared)

    async def backup_download_file(self, request: web.Request) -> web.StreamResponse:
        """Step 2: the backup as a file encrypted with the password of step 1 (token from step
        1; it serves further requests until manager_core.DOWNLOAD_GRACE_S after the file was sent
        completely once, see manager_core.Pending.use). A request with a ticket of the status writes the states of
        that ticket (sending, then its end; a refusal is its end as well); a request the status
        gives no ticket changes nothing there (web_base.DownloadStatus.claim)."""
        token = request.match_info["token"]
        if not EXPORT_TOKEN_RE.fullmatch(token):
            raise web.HTTPNotFound(text="Unknown download")
        status = self.download_status
        ticket = status.claim(token, DOWNLOAD_SENDING)
        try:
            content, filename = self.mgr.use_backup_download(token)
        except ShellyError as err:
            if ticket is not None:
                status.update(token, ticket, DOWNLOAD_FAILED, str(err))
            raise web.HTTPConflict(text=str(err)) from None
        response = web.Response(
            body=content,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
        return await send_download(request, response, token, self.mgr.backup_download_sent, status, ticket)

    async def backup_download_status(self, request: web.Request) -> web.StreamResponse:
        """State of the download of step 2 for the download dialog (web_base.DownloadStatus)."""
        return status_answer(request, self.download_status, "Unknown download")

    async def backup_import(self, request: web.Request) -> web.StreamResponse:
        """Step 1 of the import of a backup file for a device: the raw file as body
        (at most 4 MiB, kept in memory until it is imported or dropped)."""
        device_id = self.device_id_from(request)
        return web.json_response(
            await guarded(
                self.mgr.stage_backup_import(
                    device_id, request.content.iter_chunked(UPLOAD_CHUNK), request.content_length
                )
            )
        )

    async def backup_import_check(self, request: web.Request) -> web.StreamResponse:
        """Step 2: open the staged file with its password and check it; returns the summary."""
        body = await json_body(request)
        return web.json_response(await guarded(self.mgr.check_backup_import(body.get("token"), body.get("password"))))

    async def backup_import_confirm(self, request: web.Request) -> web.StreamResponse:
        """Step 3: store the checked file as a backup of its device (a device backup with the
        key entered, see Manager.confirm_backup_import)."""
        body = await json_body(request)
        entry = translated(
            lambda: self.mgr.confirm_backup_import(body.get("token"), user_from(request.headers), body.get("key"))
        )
        return web.json_response({"backup": entry})

    async def backup_import_cancel(self, request: web.Request) -> web.StreamResponse:
        """Discard the staged backup file."""
        self.mgr.cancel_backup_import((await json_body(request)).get("token"))
        return web.json_response({"ok": True})

    async def backup_store_export(self, request: web.Request) -> web.StreamResponse:
        """Step 1 of a backup export: generate the export password (returned once) and the
        token of the download (valid until manager_core.DOWNLOAD_GRACE_S after the file was sent
        completely once)."""
        await json_body(request)
        prepared = await guarded(self.mgr.prepare_backup_store_export(user_from(request.headers)))
        self.export_status.prepared(prepared["token"], prepared["expires_in"])
        return web.json_response(prepared)

    async def backup_store_export_download(self, request: web.Request) -> web.StreamResponse:
        """Step 2: the backup export ZIP as download (token from step 1; each request writes its
        own file, see web_base.send_export)."""
        return await send_export(
            request, lambda token: self.mgr.build_backup_store_export(token, self.app_version),
            self.mgr.backup_store_export_sent, self.export_status,
        )

    async def backup_store_export_status(self, request: web.Request) -> web.StreamResponse:
        """State of the download of step 2 for the backup export dialog (web_base.DownloadStatus)."""
        return status_answer(request, self.export_status, "Unknown export")

    async def backup_store_import(self, request: web.Request) -> web.StreamResponse:
        """Step 1 of a backup import: the export file (or one part of it, see
        web_base.part_headers) as body, streamed to disk; its size is limited by the
        option import_max_mb (a combined export of earlier versions holds the firmware too)."""
        too_large = f"File larger than the maximum import size ({self.mgr.import_max // 1048576} MB, Settings)"
        length, total, offset, transfer = part_headers(request, self.mgr.import_max, too_large)
        return web.json_response(
            await guarded(
                self.mgr.stage_backup_store_import_part(
                    request.content.iter_chunked(UPLOAD_CHUNK), length, total, offset, transfer
                )
            )
        )

    async def backup_store_import_check(self, request: web.Request) -> web.StreamResponse:
        """Step 2: check the backups of the staged export with its password; returns the summary."""
        body = await json_body(request)
        return web.json_response(
            await guarded(self.mgr.check_backup_store_import(body.get("token"), body.get("password")))
        )

    async def backup_store_import_confirm(self, request: web.Request) -> web.StreamResponse:
        """Step 3: store the backups of the checked import that are not stored yet – only
        with "acknowledged": true (a sealed export proves no origin); "keep_first_start":
        true (welcome dialog) leaves an open first-start question open."""
        body = await json_body(request)
        try:
            counts = await self.mgr.confirm_backup_store_import(
                body.get("token"), user_from(request.headers), body.get("acknowledged"), body.get("keep_first_start")
            )
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from None
        except ShellyError as err:
            raise web.HTTPConflict(text=str(err)) from None
        except OSError as err:  # the reason only, no path below /data
            raise not_stored(err, "Backup import not stored") from None
        return web.json_response(counts)

    async def backup_store_import_cancel(self, request: web.Request) -> web.StreamResponse:
        """Discard the staged backup import."""
        self.mgr.cancel_backup_store_import((await json_body(request)).get("token"))
        return web.json_response({"ok": True})
