"""Routes of the Devices tab: checks, installations (also scheduled and downgrades),
device settings (one device, or one setting on multiple devices), restart, passwords
(single and several devices), ignore, reload, remove from list, the diagnosis of a device
that did not answer ("Try again"), the certificate of a device reached over HTTPS (read it,
trust it, trust several), the HTTPS certificate the app makes for a Shelly (set up, replace,
remove; set up on multiple devices one after the other; close the result), the text for a
bug ticket and hiding the card "Getting started".

A certificate is trusted only with confirm and the SHA-256 the user reviewed (the
manager reads the certificate again and refuses another one); a changed certificate and
"Trust all" also need acknowledged. Setting up, replacing and removing a certificate need
confirm and acknowledged (the tick of the second step); "replace" must match the device.
One setting on multiple devices needs confirm (checked by the manager). A restart and a
new name of a Shelly need confirm.

An installation is bound to the SHA-256 shown to the user and needs the confirmation
flags (confirm; a downgrade or a store fallback also acknowledged; a beta version
beta_acknowledged, also when scheduled) – checked here and again by the manager.
"""

import contextlib
import re

from aiohttp import web
from events import user_from
from manager import Manager
from manager_core import BLOCK_PLANNED
from manager_installs import APPROVAL_STALE, CERT_REMOVE, CERT_REPLACE, CERT_SETUP
from shelly import ShellyError
from web_base import Background, Handlers, confirmed_body, guarded, json_body, translated, unconfirmed

SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class DeviceRoutes(Handlers):
    """Handlers of the Devices tab and the device dialogs."""

    def __init__(self, mgr: Manager, background: Background, app_version: str) -> None:
        """app_version: named in the text for a bug ticket."""
        super().__init__(mgr, background)
        self.app_version = app_version

    async def probe(self, request: web.Request) -> web.StreamResponse:
        """"Try again" of a device that did not answer: address, port and answer, with
        the times. A device that answers at a new address from Home Assistant is checked
        in the background (step "check": ok = started, skipped = why not; see
        Manager.probe_device)."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        steps = await guarded(self.mgr.probe_device(device_id, reserve=True))
        if steps.get("check", {}).get("state") == "ok":
            self.run_device_check(device_id, user_from(request.headers))
        return web.json_response(steps)

    async def certificate_probe(self, request: web.Request) -> web.StreamResponse:
        """Read the certificate the device presents now (read only, for the review
        dialogs); answers the certificate view with it. A changed certificate that is the
        trusted one again: the device is checked in the background if nothing blocks it
        (so its status clears)."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        cert, restored = await guarded(self.mgr.probe_certificate(device_id))
        if restored:
            self.check_if_free(device_id, user_from(request.headers))
        return web.json_response(cert)

    async def certificate_trust(self, request: web.Request) -> web.StreamResponse:
        """Trust the certificate of a device: {"confirm": true, "sha256": the reviewed
        SHA-256 (64 hex), "acknowledged": true for a changed certificate}. Afterwards the
        device is checked in the background if nothing blocks it. Answers the certificate
        view."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        sha = body.get("sha256")
        acknowledged = body.get("acknowledged", False)
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or not isinstance(acknowledged, bool):
            raise unconfirmed()
        user = user_from(request.headers)
        cert = await guarded(self.mgr.trust_certificate(device_id, sha, acknowledged=acknowledged, user=user))
        self.check_if_free(device_id, user)
        return web.json_response(cert)

    async def certificate_http(self, request: web.Request) -> web.StreamResponse:
        """"Back to HTTP" for a device that switched HTTPS off: {"confirm": true,
        "acknowledged": true} (both required). The server takes the evidence again (409 if
        the Shelly answers over HTTPS again or not over HTTP as the same device), drops the
        pin and reaches the device over http from then on; afterwards the device is checked
        in the background if nothing blocks it. Answers {"http": true}."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        if body.get("acknowledged") is not True:
            raise unconfirmed()
        user = user_from(request.headers)
        await guarded(self.mgr.back_to_http(device_id, acknowledged=True, user=user))
        self.check_if_free(device_id, user)
        return web.json_response({"http": True})

    async def certificate_create(self, request: web.Request) -> web.StreamResponse:
        """Set up ({"replace": false}, device reached over HTTP) or replace ({"replace":
        true}, trusted certificate) the HTTPS certificate of a Shelly with one the app makes:
        {"confirm": true, "acknowledged": true, "replace": bool} (else 400). Runs in the
        background (the device restarts); progress and result are the state's cert_job.
        409 while another certificate job runs, when the certificate state does not fit
        "replace", when the device cannot take one, or with the reason it cannot start now."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        replace = body.get("replace")
        if body.get("acknowledged") is not True or not isinstance(replace, bool):
            raise unconfirmed()
        kind = CERT_REPLACE if replace else CERT_SETUP
        user = user_from(request.headers)
        # synchronous: a second request gets 409
        translated(lambda: self.mgr.reserve_certificate(device_id, kind, user))
        self.background(self.mgr.run_certificate_job())
        return web.json_response({"started": True}, headers={"Cache-Control": "no-store"})

    async def certificate_remove(self, request: web.Request) -> web.StreamResponse:
        """Remove the HTTPS certificate of a Shelly with a trusted certificate ({"confirm":
        true, "acknowledged": true}, else 400): runs in the background like certificate_create
        (afterwards the device shows its factory certificate for review, or HTTPS is off)."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        if body.get("acknowledged") is not True:
            raise unconfirmed()
        user = user_from(request.headers)
        translated(lambda: self.mgr.reserve_certificate(device_id, CERT_REMOVE, user))
        self.background(self.mgr.run_certificate_job())
        return web.json_response({"started": True}, headers={"Cache-Control": "no-store"})

    async def certificates_create_many(self, request: web.Request) -> web.StreamResponse:
        """Set up the HTTPS certificate on multiple Shellys reached over HTTP, one after the
        other, each with its own certificate and key: {"confirm": true, "acknowledged": true,
        "devices": [id, …]} (else 400). The run is reserved here (400 for an empty, too long or
        unknown selection, 409 while another certificate job runs) and runs in the background;
        progress and result per device are the state's cert_job (its "run"). Devices that
        cannot take a certificate at their turn are skipped with the reason. Answers
        {"started": true, "total": number of devices}."""
        body = await confirmed_body(request)
        if body.get("acknowledged") is not True:
            raise unconfirmed()
        user = user_from(request.headers)
        # synchronous: a second request gets 409
        ids = translated(lambda: self.mgr.reserve_certificate_run(body.get("devices"), user))
        self.background(self.mgr.run_certificate_run())
        return web.json_response({"started": True, "total": len(ids)}, headers={"Cache-Control": "no-store"})

    async def certificate_close(self, request: web.Request) -> web.StreamResponse:
        """The dialog showed the result of the finished certificate job: forget it (no effect
        while it runs)."""
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        self.mgr.clear_cert_job()
        return web.json_response({"closed": True})

    async def certificates_trust(self, request: web.Request) -> web.StreamResponse:
        """"Trust all": {"confirm": true, "acknowledged": true, "devices": [{"id",
        "sha256"}, …]} – devices whose certificate is not trusted yet, each trusted on its
        own and then checked in the background if nothing blocks it. Answers
        {"results": [{"id", "name", "result": ok|error|skipped, "message"}]}."""
        body = await confirmed_body(request)
        if body.get("acknowledged") is not True:
            raise unconfirmed()
        user = user_from(request.headers)
        results = await guarded(self.mgr.trust_certificates(body.get("devices"), user=user))
        for result in results:
            if result["result"] == "ok":
                self.check_if_free(result["id"], user)
        return web.json_response({"results": results})

    async def report(self, request: web.Request) -> web.StreamResponse:
        """Text of "Details for a bug ticket" (names and addresses masked, no passwords)."""
        device_id = self.device_id_from(request)
        return web.json_response({"text": await self.mgr.device_report(device_id, self.app_version)})

    async def hide_getting_started(self, request: web.Request) -> web.StreamResponse:
        """"Hide" on the card "Getting started"."""
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        self.mgr.hide_getting_started()
        return web.json_response({"hidden": True})

    async def scan(self, request: web.Request) -> web.StreamResponse:
        """Start a manual check in the background."""
        translated(lambda: self.mgr.reserve_check("all"), bad=())  # synchronous: a second request gets 409
        self.background(self.mgr.scan(user=user_from(request.headers)))
        return web.json_response({"started": True})

    async def check_device(self, request: web.Request) -> web.StreamResponse:
        """Start the check of a single device in the background (no installation)."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        self.start_device_check(device_id, user_from(request.headers))
        return web.json_response({"started": True})

    async def offer_now(self, request: web.Request) -> web.StreamResponse:
        """"Offer update now": lift the hold of the version held back for this device
        (option offer_after_days) and check the device in the background, which then
        provides it (installed only after an approval)."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        user = user_from(request.headers)
        if not self.mgr.held_version(device_id):
            raise web.HTTPConflict(text="No update is held back for this device")
        # Reserve the check first: if it cannot start now (409), the hold stays as it is
        translated(lambda: self.mgr.reserve_check("device", device_id), bad=())
        self.mgr.release_hold(device_id, user)
        self.run_device_check(device_id, user)
        return web.json_response({"started": True})

    def start_device_check(self, device_id: str, user: str) -> None:
        """Reserve and start the check of one device in the background (409 if it
        cannot start now)."""
        translated(lambda: self.mgr.reserve_check("device", device_id), bad=())  # synchronous: no double start
        self.run_device_check(device_id, user)

    def check_if_free(self, device_id: str, user: str) -> bool:
        """Start the check of one device in the background if nothing blocks it now
        (reserve_check); False if it was not started."""
        try:
            self.mgr.reserve_check("device", device_id)
        except (ShellyError, ValueError):  # busy, or the device left the list meanwhile
            return False
        self.run_device_check(device_id, user)
        return True

    def run_device_check(self, device_id: str, user: str) -> None:
        """Run the reserved check of one device in the background."""

        async def run() -> None:
            """Single-device check; failures are already logged by the manager."""
            with contextlib.suppress(ShellyError, KeyError):
                await self.mgr.check_device(device_id, user=user)

        self.background(run())

    async def install(self, request: web.Request) -> web.StreamResponse:
        """Start an approved installation, bound to the SHA-256 shown to the user.

        {"downgrade": true} (Gen2+): install the stored older version with that
        SHA-256; needs the second confirmation ("acknowledged": true) as well.
        {"at": "YYYY-MM-DDTHH:MM"}: schedule the installation instead (local time of
        Home Assistant, at most 7 days ahead; updates only). A beta version needs
        "beta_acknowledged": true, also when scheduled. Installing a device now drops
        its scheduled installation."""
        device_id = self.device_id_from(request)
        body = await confirmed_body(request)
        sha = body.get("sha256")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise unconfirmed()
        if body.get("downgrade") is True:
            if body.get("acknowledged") is not True:
                raise unconfirmed()
            blocker = self.mgr.downgrade_blocker(device_id)
            if blocker:
                raise web.HTTPConflict(text=blocker)
            if self.mgr.downgrade_match(device_id, sha) is None:
                raise web.HTTPConflict(text="The selected version is not available for a downgrade (anymore)")
            self.background(self.mgr.install(device_id, sha, approved_by=user_from(request.headers), downgrade=True))
            return web.json_response({"started": True})
        # The rule the device list shows (install_blocker), checked before a scheduled
        # installation is dropped below; a scheduled one may be installed now
        blocker = self.mgr.install_blocker(device_id)
        if blocker is not None and blocker != BLOCK_PLANNED:
            raise web.HTTPConflict(text=self.mgr.install_block_text(blocker))
        if not self.mgr.approval_matches(device_id, sha):
            raise web.HTTPConflict(text=APPROVAL_STALE)
        # A stored version offered without the server's answer needs the risk acknowledgment
        if self.mgr.devices[device_id].get("store_fallback") and body.get("acknowledged") is not True:
            raise unconfirmed()
        restart_first = body.get("restart", False)  # "Restart the device first"
        if not isinstance(restart_first, bool):
            raise web.HTTPBadRequest(text="restart: true or false expected")
        if restart_first and not self.mgr.devices[device_id].get("install_failed"):
            raise web.HTTPBadRequest(text="A restart first is only offered after a failed installation")
        if self.mgr.devices[device_id].get("beta") and body.get("beta_acknowledged") is not True:
            raise unconfirmed()
        user = user_from(request.headers)
        if "at" in body:
            at = translated(lambda: self.mgr.plan_install(device_id, sha, body["at"], user, restart_first))
            return web.json_response({"scheduled": True, "at": int(at)})
        self.mgr.cancel_plan(device_id, user, reason="installed_now")
        self.background(self.mgr.install(device_id, sha, approved_by=user, restart_first=restart_first))
        return web.json_response({"started": True})

    async def planned_cancel(self, request: web.Request) -> web.StreamResponse:
        """Cancel the scheduled installation of a device."""
        device_id = self.device_id_from(request)
        await confirmed_body(request)
        if not self.mgr.cancel_plan(device_id, user_from(request.headers)):
            raise web.HTTPConflict(text="No installation is scheduled for this device (anymore)")
        return web.json_response({"cancelled": True})

    async def wifi_signal(self, request: web.Request) -> web.StreamResponse:
        """Wi-Fi signal of the device, read now (installation dialog). A POST with an empty
        JSON object: the request contacts the Shelly, so it needs the CSRF token."""
        device_id = self.device_id_from(request)
        await json_body(request)
        return web.json_response(await guarded(self.mgr.wifi_signal(device_id)))

    async def device_health(self, request: web.Request) -> web.StreamResponse:
        """Health of the device, read now (status dialog): {"health": {...}}. A POST with an
        empty JSON object: the request contacts the Shelly, so it needs the CSRF token."""
        device_id = self.device_id_from(request)
        await json_body(request)
        return web.json_response(await guarded(self.mgr.device_health(device_id)))

    async def downgrades(self, request: web.Request) -> web.StreamResponse:
        """Stored older stable versions for a downgrade (Gen1: none)."""
        device_id = self.device_id_from(request)
        dev = self.mgr.devices[device_id]
        return web.json_response(
            {
                "installed": dev.get("version"),
                "type": dev.get("type"),
                "versions": self.mgr.downgrade_versions(device_id),
                "blocked": self.mgr.downgrade_blocker(device_id),
            }
        )

    async def changelog(self, request: web.Request) -> web.StreamResponse:
        """Changelog between installed and offered version (plain text entries)."""
        entries = self.mgr.changelog_for(self.device_id_from(request))
        return web.json_response({"available": entries is not None, "versions": entries or []})

    async def settings_refresh(self, request: web.Request) -> web.StreamResponse:
        """Read the live settings from the Shelly before editing. "setting" (optional) names
        the setting whose dialog opens: only its values are read and answered; an unknown
        one is 400 (checked by the manager)."""
        device_id = self.device_id_from(request)
        body = await json_body(request)
        return web.json_response(await guarded(self.mgr.refresh_settings(device_id, body.get("setting"))))

    async def password_state(self, request: web.Request) -> web.StreamResponse:
        """Read the password protection live from the Shelly before the password dialog
        ({protected, password_set}, for Gen1 also the stored user name as username)."""
        device_id = self.device_id_from(request)
        return web.json_response(await guarded(self.mgr.read_protection(device_id)))

    async def settings_change(self, request: web.Request) -> web.StreamResponse:
        """Write validated settings to the Shelly (logged with the HA user). A new name
        ("name") needs "confirm": true (else 400); other settings do not."""
        device_id = self.device_id_from(request)
        body = await json_body(request)
        if body.pop("confirm", None) is not True and "name" in body:
            raise unconfirmed()
        user = user_from(request.headers)
        settings, restart, verified, not_applied = await guarded(self.mgr.change_settings(device_id, body, user))
        return web.json_response(
            {**settings, "restart_required": restart, "verified": verified, "not_applied": not_applied}
        )

    async def restart(self, request: web.Request) -> web.StreamResponse:
        """Restart the Shelly ({"confirm": true}, else 400); the row shows "Restarting" until
        it answers again."""
        device_id = self.device_id_from(request)
        await confirmed_body(request)
        await guarded(self.mgr.restart_watched(device_id))
        self.background(self.mgr.watch_restart(device_id))
        return web.json_response({"started": True})

    async def device_password(self, request: web.Request) -> web.StreamResponse:
        """Password dialog actions (mode: store | enable | change | remove | forget).

        The confirmation flags are checked again by the manager; keep=false
        (enable/change) verifies the new password without storing it; username is the
        optional Gen1 user name of store/enable (validated by the manager). The password
        is never returned – the answer only carries the device's protection status
        and whether credentials are stored."""
        device_id = self.device_id_from(request)
        body = await json_body(request)
        mode, password, username = body.get("mode"), body.get("password"), body.get("username")
        keep = body.get("keep", True)   # enable/change: store the new password in this app
        if (
            not isinstance(mode, str)
            or (password is not None and not isinstance(password, str))
            or (username is not None and not isinstance(username, str))
            or not isinstance(keep, bool)
        ):
            raise web.HTTPBadRequest(text="Invalid password request")
        result = await guarded(
            self.mgr.set_device_password(
                device_id,
                mode,
                password,
                confirm=body.get("confirm"),
                acknowledged=body.get("acknowledged"),
                user=user_from(request.headers),
                keep=keep,
                username=username,
            )
        )
        return web.json_response(
            {"protected": result.get("protected"), "password_set": self.mgr.credentials.has_device_password(device_id)}
        )

    async def devices_passwords(self, request: web.Request) -> web.StreamResponse:
        """Password action for several devices (mode: store | set), each device on
        its own; returns the result per device. username is the optional user name of the
        Gen1 devices. The password is never returned."""
        body = await json_body(request)
        password, username = body.get("password"), body.get("username")
        keep = body.get("keep", True)
        if (
            (password is not None and not isinstance(password, str))
            or (username is not None and not isinstance(username, str))
            or not isinstance(keep, bool)
        ):
            raise web.HTTPBadRequest(text="Invalid password request")
        results = await guarded(
            self.mgr.set_passwords(
                str(body.get("mode")), body.get("devices"), password, confirm=body.get("confirm"),
                acknowledged=body.get("acknowledged"), user=user_from(request.headers), keep=keep,
                username=username,
            )
        )
        return web.json_response({"results": results})

    async def devices_settings(self, request: web.Request) -> web.StreamResponse:
        """One setting on multiple devices: {"setting", "value", "devices": [id, …],
        "confirm": true}; each device is set and read back on its own, none is restarted.
        Answers {"results": [{"id", "name", "result": ok|error|skipped, "message",
        "restart_required"}, …]} – an error of a device stays in its result; an invalid
        request as a whole is 400."""
        body = await json_body(request)
        results = await guarded(
            self.mgr.set_settings(
                body.get("setting"), body.get("value"), body.get("devices"), confirm=body.get("confirm"),
                user=user_from(request.headers),
            )
        )
        return web.json_response({"results": results})

    async def ignore(self, request: web.Request) -> web.StreamResponse:
        """Ignore or resume a device (local only, no device request)."""
        device_id = self.device_id_from(request)
        ignored = (await json_body(request)).get("ignored")
        translated(lambda: self.mgr.set_ignored(device_id, ignored), conflict=())
        return web.json_response({"ignored": bool(self.mgr.devices[device_id].get("ignored"))})

    async def forget_device(self, request: web.Request) -> web.StreamResponse:
        """Remove from list: forget a device removed from Home Assistant (its stored
        data and password; logged with the HA user). Needs {"confirm": true}."""
        device_id = self.device_id_from(request)
        body = await json_body(request)
        user = user_from(request.headers)
        translated(lambda: self.mgr.forget_device(device_id, confirm=body.get("confirm"), user=user))
        return web.json_response({"ok": True})

    async def reload_device(self, request: web.Request) -> web.StreamResponse:
        """Reload Device Info: re-read identity, firmware and status from the device
        only (no manufacturer request). Answers {"warning": text or null}."""
        device_id = self.device_id_from(request)
        await json_body(request)  # no parameters, but the JSON/CSRF rules apply
        return web.json_response(await guarded(self.mgr.reload_device(device_id)))
