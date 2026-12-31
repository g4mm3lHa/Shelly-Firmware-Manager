"""Manager, layer 7 of 9: installations and downgrades, what the download server needs to
serve the files, and the HTTPS certificate the app makes for a Shelly (set up, replace,
remove: a job with a restart of the device, see run_certificate_job; set up on several
devices one after the other, see run_certificate_run).

Installations are always started manually and bound to the SHA-256 of the provided
file. Several run in parallel up to a limit (asyncio.Semaphore); nothing starts during
a check. Success is only reported when the device answers with exactly the target
version. A confirmed intermediate version is followed by a check of the device, so the
next step is provided at once (installed only after a new approval). The one exception to
the manual start is the option ha_install_event: an event of Home Assistant starts the
stable updates that are ready (see install_from_ha).
"""

import asyncio
import contextlib
import datetime
import hmac
import logging
import re
import secrets
import ssl
import time
import traceback
from collections.abc import Callable
from typing import Any

import aiohttp
import data_paths
import device_cert
import device_tls
import ha_sensors
import shelly
import shelly_cloud
import shelly_net
from manager_checks import (
    CERT_JOB_RUNNING,
    CERT_NOT_SUPPORTED,
    CERT_OFFER_MANAGE,
    CERT_OFFER_SETUP,
    CERT_SKIP_UNKNOWN,
    CERT_STATE_MOVED,
    Checks,
    certificate_firmware,
)
from manager_core import (
    BLOCK_CERTIFICATE,
    BLOCK_DOWNLOAD_BASE,
    BLOCK_GEN1,
    BLOCK_IGNORED,
    BLOCK_INSTALLING,
    BLOCK_NOT_PROVIDED,
    BLOCK_PLANNED,
    BLOCK_SCANNING,
    BLOCK_SCHEDULE,
    BLOCKER_TEXTS,
    CERT_STATE_TRUSTED,
    CERTIFICATE_ERRORS,
    DOWNLOAD_BASE_MESSAGES,
    HEALTH_BLOCK_TEXTS,
    PIN_ORIGIN_APP,
    PIN_ORIGIN_OTHER,
    STATUS_ASLEEP,
    STATUS_AVAILABLE,
    STATUS_CURRENT,
    STATUS_ERROR,
    STATUS_INSTALLING,
    STATUS_READY,
    STATUS_UNCLEAR,
    Device,
    answers_other,
    cert_state,
    fingerprint,
    holds_file,
    https_origin,
    is_https,
    markdown_text,
    needs_review,
    pin_origin,
    refuse_other,
    section_of,
    seen_entry,
    short_fingerprint,
    unexpected_text,
    unreachable,
    valid_https_on,
    valid_pin,
)
from shelly import (
    ANOTHER_SHELLY,
    PASSWORD_NEEDED,
    AuthBlockedError,
    AuthError,
    DeviceAuth,
    DeviceError,
    OtherDeviceError,
    RejectedError,
    ShellyError,
    UnsupportedError,
    error_text,
)
from shelly_net import HTTPS_PORT

log = logging.getLogger("sfm.manager")

# Waiting for the result of an installation. Gen2+ over the device WebSocket: the
# device's own OTA events decide (see _await_over_events); without them (Gen1, HTTP
# fallback, WebSocket lost before the update was applied) the version is polled.
# Refusal of an approval whose file is not provided (anymore), also for a Gen1 device while
# Gen1 updates are disabled
APPROVAL_STALE = "Approval does not match the provided update (anymore)"
# Pre-check of an installation: another device answers at the address, or the device runs another build
DEVICE_CHANGED = "Device or firmware changed since the check – please check again"

INSTALL_FIRST_CHECK_S = 30  # polling: wait after the update command

INSTALL_POLL_S = 10  # polling: then check every 10 s

# No download request: give up after 2 min (a Shelly may still answer with the old
# version for a while after accepting the update)
INSTALL_NO_DOWNLOAD_S = 120

INSTALL_WAIT_S = 300  # polling: upper limit (5 min) in case the Shelly gets stuck

OTA_TEXT_MAX = 1000  # characters of an ota_error message (_ota_error_text) on the device and in the log
OTA_STALL_S = 60  # events: no new progress for 60 s = the update got stuck
OTA_STALL_WEAK_S = 120  # the same with a weak Wi-Fi signal (WEAK_RSSI or lower at the start)
OTA_RESTART_WAIT_S = 30  # events: after 100 % the Shelly must restart within 30 s
OTA_BOOT_WAIT_S = 90  # events: and report the target version within 90 s after the restart
OTA_POLL_S = 5  # events: query interval around the restart
OTA_TICK_S = 1  # events: check interval while the update runs

# Two-step update (see _await_second_pass): firmware that reorganises the memory of a Gen2+
# device installs in two passes. The device restarts on its old version and, after a pause
# of about 1.5 min, downloads and installs the update a second time by itself. The app
# never sends a second command; it waits for the second pass to start, then for its result.
TWO_STEP_VERSION = (2, 2, 0)  # first version that reorganises the memory (major, minor, patch)
TWO_STEP_START_S = 180  # the second pass must start within 3 min (download again, or a restart)
TWO_STEP_USUAL_S = 150  # it usually starts within 2.5 min (longer = late: the pill turns yellow)
# Once the device downloads the file again, the whole second pass (download, writing, restart)
# must end within this time: the download server reports no progress, so one total limit applies
TWO_STEP_FINISH_S = INSTALL_WAIT_S

# "Restart the device first" (retry after a failed installation): after the restart
# command the device goes down, then it must answer again within RESTART_WAIT_S
RESTART_SETTLE_S = 1  # wait before the first query
RESTART_DOWN_S = 30  # a device that still answers is queried this long for going down
RESTART_DOWN_POLL_S = 1  # query interval until it stops answering
RESTART_WAIT_S = 120  # the device must answer again within 2 minutes
RESTART_POLL_S = 3  # query interval while waiting for its answer
RESTART_UPTIME_MARGIN_S = 2  # running time this much shorter than the time since the command = restarted

MAX_SERVED_IPS = 16  # download diagnosis: client addresses recorded per file

# Weak Wi-Fi before the update command: the pre-check and the command are tried again
# while the Shelly does not answer (time-out, connection error) – up to PRECHECK_ATTEMPTS
# attempts within PRECHECK_WINDOW_S. A refusal of the device (password, other device,
# other firmware) is never repeated (a first "Not committed" is answered with one restart,
# see UPDATE_NOT_COMMITTED), and the command only if it surely never left.
PRECHECK_ATTEMPTS = 5
PRECHECK_WINDOW_S = 60
PRECHECK_PAUSE_S = 5  # pause between two attempts
# Reading running time and Wi-Fi signal: optional, never stops an installation – except a
# refused or blocked sign-in before the update command (the command would be refused the
# same way). After the command such a refusal counts as an unknown running time, and no
# further signed request goes to the device in this installation (_read_link).
LINK_TIMEOUT_S = 5
# The comparison after a confirmed update is not made then (its reads are signed): its reason
SIGNIN_REFUSED_COMPARISON = (
    "The Shelly refused or blocked the sign-in during the installation – settings not read again"
)
# Refusal of the update command with this code ("Failed precondition") and a message that
# names the commit ("Not committed"): the Gen2+ Shelly has not yet committed its running
# firmware (e.g. right after a downgrade) and does so at its next restart. The app then
# restarts it once (update and downgrade; not when this installation already restarted it),
# waits up to RESTART_WAIT_S for it and sends the command once more; the activity log notes
# the restart (field not_committed). A second refusal is an error: for an installation this
# refusal reads RESTART_BEFORE_UPDATE (the installation dialog offers "Restart & install",
# the retry of a failed installation, pre-ticked); another message of this code, and any
# refusal of a downgrade, keep the device's own answer.
UPDATE_NOT_COMMITTED = -109
# Error of an installation the Shelly refused with UPDATE_NOT_COMMITTED after this installation
# already restarted it
RESTART_BEFORE_UPDATE = "The Shelly must restart before the next update – use Restart & install"
# Error of an installation whose device did not come back after a restart (RESTART_WAIT_S)
RESTART_NO_ANSWER = "The device did not answer within 2 minutes after its restart – nothing was installed"
WEAK_RSSI = -80  # dBm and lower: weak signal (as the check list of the installation dialog)

# Steps of an installation as the status pill shows them (install_step_view), in their
# order. Per step: the time it usually takes at most (longer = "late": the pill turns
# yellow), counted from the last progress or answer of the Shelly, else from the start of
# the step; the pre-check is late also from its second attempt on.
INSTALL_STEPS = ("backup", "restart", "precheck", "install", "reboot", "verify")
STEP_USUAL_S = {"backup": 60, "restart": 60, "precheck": 5, "install": 30, "reboot": 15, "verify": 30}
STEP_USUAL_POLLING_S = 120  # "install" without OTA events (Gen1, HTTP fallback): no progress is reported

TEST_PATH = "/connection-test/"  # path of the test address on the download server (download_server)

TEST_TRIES = 3  # connection test without a chosen device: devices tried at most while none answers

TEST_FROM_MAX = 8  # connection test: other client addresses recorded at most

# HTTPS certificate the app makes for a Shelly (run_certificate_job): kinds of the job …
CERT_SETUP = "setup"  # a new certificate for a device reached over HTTP
CERT_REPLACE = "replace"  # a new certificate in place of the trusted one (sent over the pinned HTTPS origin)
CERT_REMOVE = "remove"  # the device's own certificate removed (factory certificate or HTTPS off afterwards)
CERT_KINDS = (CERT_SETUP, CERT_REPLACE, CERT_REMOVE)
# … its steps (field step, shown by the progress dialog) …
CERT_STEP_CREATE = "create"  # key and certificate made in memory (device_cert)
CERT_STEP_SEND = "send"  # both sent to the Shelly (removal: the removal sent)
CERT_STEP_RESTART = "restart"  # Shelly.Reboot and the wait for the device
CERT_STEP_VERIFY = "verify"  # the certificate presented after the restart compared with the new one
# … what a device shows after the removal (field after) …
CERT_AFTER_FACTORY = "factory"  # a certificate at port 443 (normally the factory one): kept as tls_seen
CERT_AFTER_HTTP = "http"  # port 443 refuses, the same device answers over plain HTTP: back to http at once
# Polls in a row that must find port 443 refusing and the same device answering over HTTP before a
# removal counts as "HTTPS off" (port 80 of a booting Shelly may answer a moment before port 443)
CERT_HTTP_SEEN = 2
# … and how it ends ({error}: the device's own answer)
CERT_REJECTED = "The Shelly did not accept the certificate and key ({error}) – nothing was pinned"
CERT_TIMEOUT = "The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later"
CERT_MISMATCH = "The Shelly presents a different certificate than the one just created – nothing was pinned"
CERT_REMOVE_REJECTED = "The Shelly did not accept the removal of the certificate ({error})"
CERT_REMOVE_TIMEOUT = "The Shelly did not answer after its restart – check it again later"
# The removal was taken, but the restart command was refused or did not reach the device ({error}:
# that error); the pin stays and the device drops its certificate at its next restart
CERT_REMOVE_NO_RESTART = (
    "The Shelly took the removal but did not restart ({error}) – the certificate changes at its next restart"
)
# Device field of a removal of the pinned certificate the device took without a restart
# (CERT_REMOVE_NO_RESTART): {"at": seconds, "sha256": the pin it was confirmed for}. Only while it
# is recorded for the current pin may the restart of an installation switch the device back to
# http when its HTTPS went off (_back_after_restart); kept in state.json only, dropped when the
# device is switched to http, gets another pin, loses its pin or is reached over HTTPS after it
# started again (after a restart from the app, or by a check: Checks._drop_settled_removal).
CERT_REMOVAL_PENDING = "cert_removal"
# Why a device is switched straight back to http (_removed_to_http, in its app-log line)
BACK_REASON_REMOVAL = "after the removal of the certificate"
BACK_REASON_INSTALL = "HTTPS off after the restart of an installation (certificate removed before without a restart)"
# {error} of CERT_REJECTED / CERT_REMOVE_REJECTED when the device answered without an error but
# does not ask for a restart (certificate and key do not match, or nothing was taken over)
CERT_NO_RESTART = "restart_required: false"
DEVICE_REPORTS = "Device reports: "  # start of the text of a DeviceError (left out inside the texts above)
# A device answer that might echo key material ("-----" of a PEM line or a run of base64 with a
# digit, + or /): not shown, only its code (_refusal_text)
KEY_ECHO_RE = re.compile(r"-----|(?=[A-Za-z0-9+/]*[0-9+/])[A-Za-z0-9+/]{20,}")
# {error} of CERT_REJECTED for such an answer without a code
CERT_ANSWER_WITHHELD = "answer not shown"
# Set up on several devices one after the other (reserve_certificate_run): devices of one run at most …
CERT_RUN_MAX = 500
# … the reason a device of the run is skipped when it is reached over HTTPS at its turn …
CERT_SKIP_HTTPS = "The Shelly is reached over HTTPS already"
# … and the results of one device of the run (field result of run.results)
CERT_RUN_OK, CERT_RUN_ERROR, CERT_RUN_SKIPPED = "ok", "error", "skipped"
# Fields of cert_job that describe the running device, with their value before its work starts
CERT_DEVICE_FIELDS: dict[str, Any] = {
    "step": CERT_STEP_CREATE, "ok": False, "error": None, "sha256": None, "not_before": None, "not_after": None,
    "after": None,
}  # fmt: skip


# Why an install event of Home Assistant is ignored: within the cooldown (ha_sensors.COOLDOWN_S),
# or because no device has an update it may install (see Installs.install_from_ha)
HA_INSTALL_COOLDOWN = "Cooldown – installations are started at most once every 15 minutes"
HA_NO_DEVICE = "No device has an update that can be installed now"
NOTIFY_TITLE_HA = "Shelly firmware: installations started by Home Assistant"  # result of install_from_ha


class _NotCommitted(Exception):
    """The update command was refused with UPDATE_NOT_COMMITTED (refusal: the device's own
    answer) and no restart was sent in this installation yet: _command_update restarts the
    device and sends the command once more."""

    def __init__(self, refusal: DeviceError) -> None:
        """Keep the answer of the device for an error after the restart."""
        super().__init__(str(refusal))
        self.refusal = refusal


def _refusal_text(err: ShellyError) -> str:
    """The device's own answer to a refused certificate upload or removal (DeviceError
    without its "Device reports: " start, RejectedError with its HTTP status). An answer
    that might echo what was sent (KEY_ECHO_RE: a firmware that repeats the "data" argument
    would repeat the key) is replaced by its code ("code -103") or CERT_ANSWER_WITHHELD, so
    no key material reaches the job error, the app log or the UI."""
    text = error_text(err, 200).removeprefix(DEVICE_REPORTS)
    if not KEY_ECHO_RE.search(text):
        return text
    code = err.code if isinstance(err, DeviceError) else None
    return f"code {code}" if code is not None else CERT_ANSWER_WITHHELD


def _detached(err: BaseException) -> BaseException:
    """err without its traceback, its cause and the exception it was raised in: their
    frames (shelly._rpc, _put_pem) hold the pieces of the private key, which must not stay
    alive with an error that is handled later (the frames are cleared as well)."""
    if err.__traceback__ is not None:
        traceback.clear_frames(err.__traceback__)
    err.__cause__ = err.__context__ = None
    return err.with_traceback(None)


class Installs(Checks):
    """Approved installations, their verification and the download diagnosis; the HTTPS
    certificate the app makes for a Shelly (one job app-wide, cert_job)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """See ManagerCore; adds the lock of the connection test and the state of the install
        event of Home Assistant (memory only)."""
        super().__init__(*args, **kwargs)
        # Only one connection test runs at a time (_test): held by the user's test for all its
        # devices; the test after a failed installation waits for it
        self._test_lock = asyncio.Lock()
        # Installations started by the event of Home Assistant (install_from_ha; cancelled by
        # main.run_ha_events when it ends), their last start and the last time an ignored event
        # was written to the activity log (time.monotonic)
        self.ha_install: asyncio.Task[None] | None = None
        self.ha_install_at: float | None = None
        self.ha_install_discard_at: float | None = None

    # -------------------------------------------------------------------------- Installation and downgrade

    def approval_matches(self, device_id: str, sha: str) -> bool:
        """An approval is only valid while exactly this file (SHA-256) is provided –
        also for a retry after a failed installation and for a stored version offered
        while the server could not be asked (the file stays provided until the next
        check of the device; the web UI requires the risk acknowledgment for it)."""
        dev = self.devices.get(device_id) or {}
        if dev.get("gen") == 1 and not self.gen1_enabled:
            return False  # Gen1 updates disabled in the settings
        retry = dev.get("status") == STATUS_ERROR and holds_file(dev)
        return (dev.get("status") == STATUS_READY or retry) and hmac.compare_digest(str(dev.get("sha256")), sha)

    def install_blocker(self, device_id: str) -> str | None:
        """Why the provided update of the device cannot be installed now (BLOCK_* code),
        else None – the one rule for the UI (Install, selection, "Install now") and the
        start of an installation: an installation of the device, the full check, a
        schedule run, other work on the device (device_busy), an ignored device, the
        download base URL, Gen1 updates disabled, no update provided (ready, or a failed
        installation / stored fallback that keeps its file), a certificate that needs a
        review (BLOCK_CERTIFICATE: not trusted yet or changed), and last a scheduled
        installation (BLOCK_PLANNED: only "Install now" starts it). Not covered here:
        the approval itself (approval_matches binds it to the SHA-256 the user saw)."""
        dev = self.devices.get(device_id) or {}
        busy = self.device_busy(device_id)
        if busy == BLOCK_INSTALLING:
            return busy
        if self.checking:
            return BLOCK_SCANNING
        if self.schedule_running is not None:
            return BLOCK_SCHEDULE
        if busy:
            return busy
        if dev.get("ignored"):
            return BLOCK_IGNORED
        if self.download_base_issue:
            return BLOCK_DOWNLOAD_BASE
        if dev.get("gen") == 1 and not self.gen1_enabled:
            return BLOCK_GEN1
        if not (dev.get("status") == STATUS_READY or (dev.get("status") == STATUS_ERROR and holds_file(dev))):
            return BLOCK_NOT_PROVIDED
        if needs_review(dev):
            return BLOCK_CERTIFICATE
        if dev.get("planned"):
            return BLOCK_PLANNED
        return None

    def install_block_text(self, code: str) -> str:
        """Text of an install_blocker code for the refusal of the API."""
        texts = {
            BLOCK_SCHEDULE: f"Schedule “{self.schedule_running}” is running – please try again afterwards",
            BLOCK_IGNORED: "Device is ignored – resume it first",
            BLOCK_DOWNLOAD_BASE: DOWNLOAD_BASE_MESSAGES.get(self.download_base_issue or "", ""),
            BLOCK_GEN1: APPROVAL_STALE,
            BLOCK_NOT_PROVIDED: APPROVAL_STALE,
            BLOCK_PLANNED: "Cancel the scheduled installation first",
        }
        return texts.get(code) or BLOCKER_TEXTS[code]

    async def install(
        self, device_id: str, sha: str, approved_by: str, downgrade: bool = False, restart_first: bool = False
    ) -> bool:
        """Install an approved update or downgrade (see _install_approved). True only
        if the target version is confirmed. Normally no check follows: the device
        keeps its result until the next full check or a single check of the device.
        After a confirmed update with a backup right before it, the device is compared
        with that backup (compare_after_update) – unless the device refused or blocked a
        sign-in after the update command: no further signed request goes to it in this
        action, the comparison is kept as failed with that reason instead. After a
        confirmed intermediate version the device is checked again at once (see
        _check_step; skipped after such a refusal as well, the check signs its reads).
        restart_first: restart the device and wait until it answers again before the
        installation starts (see _restart_and_wait)."""
        ok, refused = await self._install_approved(device_id, sha, approved_by, downgrade, restart_first)
        before = self._before_backups.pop(device_id, None)
        if ok and before is not None and not downgrade:
            if refused:
                self._comparison_failed(self.devices[device_id], SIGNIN_REFUSED_COMPARISON, approved_by)
            else:
                await self.compare_after_update(device_id, before, approved_by)
        await self._check_step(device_id, approved_by, refused)
        return ok

    # ------------------------------------------------------------- Installations started by Home Assistant

    def sensor_row(self, device_id: str) -> dict[str, Any]:
        """The device as the sensors in Home Assistant see it (ha_sensors.build_states): its
        name, shown section, hold and versions – never its ID, address or a message."""
        dev = self.devices[device_id]
        return {
            "name": dev.get("name"),
            "section": self.shown_section(device_id),
            "held": self.held_version(device_id) is not None,
            "installed": dev.get("version"),
            "available": dev.get("offer_version"),
        }

    def _ha_targets(self) -> list[tuple[str, str]]:
        """Devices the install event of Home Assistant installs, each with the SHA-256 of its
        provided file: exactly those the update sensor counts (ha_sensors.counted_update) whose
        file is ready and that nothing blocks (install_blocker: also a scheduled
        installation). Never a beta version, a downgrade, a retry of a failed installation or a
        stored version offered without the server's answer (both need the user's decision), and
        never a battery device: it was awake at its last check, but usually sleeps again."""
        return [
            (device_id, str(dev["sha256"]))
            for device_id, dev in self.devices.items()
            if ha_sensors.counted_update(self.sensor_row(device_id))
            and dev.get("status") == STATUS_READY
            and holds_file(dev)
            and dev.get("sha256")
            and dev.get("battery") is not True
            and not dev.get("beta")
            and not dev.get("install_failed")
            and not dev.get("store_fallback")
            and self.install_blocker(device_id) is None
        ]

    def install_from_ha(self) -> bool:
        """The event ha_sensors.INSTALL_EVENT of Home Assistant (main.run_ha_events): install the
        updates of _ha_targets in the background (user ha_sensors.HA_USER), each bound to the
        SHA-256 of its provided file, in parallel as usual. True if at least one was started.

        Nothing happens while the option ha_sensors or ha_install_event is off. An event within
        ha_sensors.COOLDOWN_S after the last one that started installations, while other work
        runs (scan_blocker, as for the check event) or without a fitting device is ignored: the
        first one of a cooldown window is written to the activity log (a warning), further ones
        within COOLDOWN_S only to the app log."""
        if self.options.get("ha_sensors") is not True or self.options.get("ha_install_event") is not True:
            return False
        now = time.monotonic()
        targets: list[tuple[str, str]] = []
        if self.ha_install_at is not None and now - self.ha_install_at < ha_sensors.COOLDOWN_S:
            reason = HA_INSTALL_COOLDOWN
        elif code := self.scan_blocker():
            reason = self.block_text(code)
        else:
            targets = self._ha_targets()
            reason = DOWNLOAD_BASE_MESSAGES.get(self.download_base_issue or "") or HA_NO_DEVICE
        if not targets:
            self._ignore_ha_install(reason, now)
            return False
        self.ha_install_at = now
        log.info("Installation of %d device(s) started by an event of Home Assistant", len(targets))
        self.ha_install = asyncio.create_task(self._install_for_ha(targets))
        return True

    def _ignore_ha_install(self, reason: str, now: float) -> None:
        """An ignored install event of Home Assistant (see install_from_ha): one activity log
        entry per cooldown window, the app log always."""
        log.warning("Install event of Home Assistant ignored: %s", reason)
        logged = self.ha_install_discard_at
        if logged is not None and now - logged < ha_sensors.COOLDOWN_S:
            return
        self.ha_install_discard_at = now
        self.events.add(
            "install", severity="warning", event="ignored", trigger="ha_event", skipped=reason,
            result=f"Ignored: {reason}", user=ha_sensors.HA_USER,
        )  # fmt: skip

    async def _install_for_ha(self, targets: list[tuple[str, str]]) -> None:
        """Install the devices of an install event (device ID, SHA-256) and send one
        notification with the sum and every failure instead of one per device. Each
        installation has its own log entries."""
        ids = {device_id for device_id, _sha in targets}
        self.notify_muted |= ids
        try:
            results = await asyncio.gather(
                *(self.install(device_id, sha, ha_sensors.HA_USER) for device_id, sha in targets),
                return_exceptions=True,
            )
        finally:
            self.notify_muted -= ids
        lines = [f"{sum(ok is True for ok in results)} of {len(targets)} installed."]
        for (device_id, _sha), ok in zip(targets, results, strict=True):
            if ok is True:
                continue
            dev = self.devices.get(device_id) or {}
            if isinstance(ok, BaseException):
                log.error("%s: unexpected error during the installation", dev.get("name"), exc_info=ok)
            ended = dev.get("status") in (STATUS_ERROR, STATUS_UNCLEAR)
            detail = markdown_text(dev.get("message"), 300) if ended else "not started"
            lines.append(f"- {markdown_text(dev.get('name'), 120)}: {detail}")
        await self.notify(NOTIFY_TITLE_HA, "\n".join(lines), "sfm_ha_install")

    async def _check_step(self, device_id: str, user: str, refused: bool = False) -> None:
        """Check a device that installed an intermediate version: the next step of the
        server is provided (log trigger "step"). Other installations and single
        checks do not delay it; skipped if it cannot start (e.g. the full check
        runs) or if the device refused or blocked a sign-in after the update command
        (refused: the check reads the device with signed requests, and none may follow
        a refusal in this action) – the device then shows the next step at its next check."""
        if device_id not in self._step_checks:
            return
        self._step_checks.discard(device_id)
        if refused:
            log.info("%s: check after the intermediate version skipped – the Shelly refused or blocked a sign-in "
                     "during the installation; the next step shows at its next check",
                     (self.devices.get(device_id) or {}).get("name"))
            return
        try:
            await self.check_device(device_id, user, trigger="step")
        except (ShellyError, KeyError) as err:
            log.info("Check after the intermediate version skipped: %s", err)

    async def _install_approved(
        self, device_id: str, sha: str, approved_by: str, downgrade: bool = False, restart_first: bool = False
    ) -> tuple[bool, bool]:
        """Install an approved update: (confirmed, refused). confirmed is True only if
        the target version is confirmed; refused: the device refused or blocked a
        sign-in after the update command (signin_refused of the steps, read before they
        are cleared), so the caller sends no further signed request.

        Several installations run in parallel, at most max_parallel_installs at a
        time; others wait for a free slot. Nothing starts during the full check or
        while the device itself is checked or restored, and each device is in progress
        at most once; other devices may be checked meanwhile. approved_by is only
        written to the log. With the option backup_before_install the settings of the
        device are backed up first; if that fails, nothing is installed.

        downgrade (Gen2+ only): install the stored older version with this
        SHA-256 instead of the provided update. The confirmation flags are checked by
        the web UI; the same install path (pre-check, download server, OTA events,
        verification of the exact target version) is used. A certificate that needs the
        user's review (needs_review) starts nothing, as for "Install now"."""
        if (
            self.checking
            or self.download_base_issue
            or needs_review(self.devices.get(device_id) or {})
            or device_id in self.installing
            or device_id in self.reloading
            or device_id in self.restoring
            or device_id in self.device_checks
        ):
            return False, False
        target = None
        if downgrade:
            target = self.downgrade_match(device_id, sha) if device_id in self.devices else None
            if target is None or self.downgrade_blocker(device_id):
                return False, False
        elif not self.approval_matches(device_id, sha):
            return False, False
        dev = self.devices[device_id]
        self.installing.add(device_id)  # no await before this: no double starts possible
        self.sensors_changed.set()  # the Home Assistant sensors show the running installation
        section = section_of(dev)  # a downgrade keeps the device in it (before the markers below go)
        dev.pop("updated", None)  # a new installation: the former "just updated" mark is obsolete
        dev.pop("after_update", None)  # and so is the comparison of the last update
        retry = dev.pop("install_failed", None) or dev.get("store_fallback")
        if retry and not downgrade:
            dev["status"] = STATUS_READY  # retry / manual option: the file is provided again (download server)
        unverified = bool(dev.get("store_fallback")) and not downgrade
        if target is not None:
            # The device now holds the older file: the download server serves it to
            # this device only while the installation runs (status installing). The
            # update provided before (if any) is provided again at the next check; a
            # stored version offered without the server's answer is discarded with it,
            # so a failed downgrade leaves no file to install
            dev.pop("store_fallback", None)
            dev.update(
                status=STATUS_INSTALLING,
                file=target["name"],
                sha256=target["sha256"],
                size=target["size"],
                pending_version=target["version"],
                pending_build=dev.get("build"),
                source_url=None,
                offer_source=None,
                downgrade=True,
                downgrade_from=section,  # the device list keeps the device in this section
            )
            self.save()
        dev["message"] = "Approved, waiting for a free installation slot"
        log.info(
            "%s %s → %s approved by %s",
            "Downgrade" if downgrade else "Installation", dev["name"], dev["pending_version"], approved_by,
        )
        entry: dict[str, Any] | None = None  # log context, set once the installation actually starts
        try:
            async with self.install_slots:
                # Option "Back up before every installation": no backup, no installation
                if self.backup_before_install:
                    self._set_step(device_id, "backup")
                await self.backup_before_installation(device_id, dev, approved_by)
                dev["message"] = "Downgrade started" if downgrade else "Installation started"
                entry = {
                    "device": dev.get("name"),
                    "type": dev.get("type"),
                    "old": dev.get("version"),
                    "new": dev.get("pending_version"),
                    "user": approved_by,
                }
                if downgrade:
                    entry["downgrade"] = True
                if unverified:
                    entry["unverified"] = True  # stored version installed without the server's answer
                if restart_first:
                    entry["restarted"] = True  # the device was restarted before the installation
                self.events.add("install", event="started", **entry)
                try:
                    ok, diagnosis = await self._install(device_id, dev, sha, restart_first, user=approved_by)
                finally:
                    restarts = self.install_steps.get(device_id) or {}
                    if restarts.get("restart_required"):
                        entry["restart_required"] = True  # restarted because the device required it
                    if restarts.get("not_committed"):
                        entry["not_committed"] = True  # restarted because the device had not committed its firmware
                if ok:
                    diagnosis = self._losses_text(device_id)  # success with connection losses: a hint line
                elif diagnosis and (tested := await self._test_after_failure(device_id, dev, diagnosis, approved_by)):
                    diagnosis = f"{diagnosis} {tested}"
                    dev["message"] = f"{dev.get('message')} {tested}"
                if ok and downgrade:
                    self._after_downgrade(dev)
                elif ok or dev.get("status") == STATUS_UNCLEAR:
                    # Confirmed update: "Recently Updated" (an intermediate version and an
                    # unconfirmed update stay in "Updates Available") until the next full
                    # check or a single check of this device
                    dev["updated"] = True
                    dev.pop("store_fallback", None)
                    if ok and dev.get("step_target") is not None:
                        self._step_checks.add(device_id)  # intermediate version: next step at once
                if ok and (self.install_steps.get(device_id) or {}).get("second_pass"):
                    entry["two_step"] = True  # installed in two passes (the log shows a hint line)
                event = "confirmed" if ok else "unconfirmed"
                self.events.add("install", ok=ok, event=event, detail=diagnosis, **entry)
                return ok, self._signin_refused(device_id)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError, KeyError, ValueError) as err:
            await self._note_certificate(dev, err)  # a certificate that needs a review: keep the presented one
            # The text of an ota_error is longer: the device's error, what it means, what to check
            limit = OTA_TEXT_MAX if isinstance(err, shelly.OtaError) else 500
            message = error_text(err, limit) or type(err).__name__
            tested = await self._test_after_failure(device_id, dev, err, approved_by)
            self._install_failed(dev, entry, downgrade, f"{message} {tested}" if tested else message)
            return False, False
        except Exception as err:
            # An error no code path expects must not leave the device "installing"
            log.exception("%s: unexpected error during the installation", dev.get("name"))
            self._install_failed(dev, entry, downgrade, unexpected_text(err))
            return False, False
        finally:
            self.installing.discard(device_id)
            self.sensors_changed.set()  # the Home Assistant sensors drop the ended installation
            self.install_steps.pop(device_id, None)
            dev.pop("downgrade", None)
            dev.pop("downgrade_from", None)
            self.cleanup_firmware()  # housekeeping only, stored firmware stays
            self.save()

    def _install_failed(self, dev: Device, entry: dict[str, Any] | None, downgrade: bool, message: str) -> None:
        """Record a failed installation on the device and in the activity log (entry:
        log context, None if the installation never started). A failed update keeps its
        file for a retry (marker install_failed); a failed downgrade provides nothing (no
        marker, the store fallback was discarded at its start): the device shows the error
        until its next check decides. A failed installation is no error of the device at its
        last check (the marker device_failed is dropped, see health_blocker). The app log gets
        one line in any case, also for an installation that never started."""
        log.warning("%s: %s failed: %s", dev.get("name"), "downgrade" if downgrade else "installation", message)
        dev.update(status=STATUS_ERROR, message=message)
        dev.pop("device_failed", None)
        if not downgrade and dev.get("file"):
            # Stays in "Updates available" with its file for a retry until the next
            # full check or a single check of this device
            dev["install_failed"] = True
        if entry:
            self.events.add("install", ok=False, event="failed", detail=message, **entry)

    @staticmethod
    def _after_downgrade(dev: Device) -> None:
        """After a confirmed downgrade: a newer version known from the last check is
        shown as available again (it is provided at the next check)."""
        offer = dev.get("offer_version")
        try:
            newer = bool(offer) and shelly.parse_version(offer) > shelly.parse_version(dev.get("version"))
        except ShellyError:
            newer = False
        if newer:
            dev.update(
                status=STATUS_AVAILABLE,
                message=f"Downgraded to {dev.get('version')} – a newer version is provided again at the next check",
            )
        else:
            dev["message"] = f"Downgraded to {dev.get('version')}"

    async def _device_info(self, dev: Device, auth_for: Callable[[int], DeviceAuth | None]) -> dict[str, Any]:
        """shelly.device_info of the device of an installation (auth_for: its credentials
        lookup). Another device at its address (another MAC address than the known one or
        another generation, see refuse_other) is refused with OtherDeviceError at its
        /shelly answer, before any credentials are sent – also when that answer lacks a
        field that Shelly.GetDeviceInfo would have to fill in."""
        return await shelly.device_info(
            self.session, dev["origin"], auth_for, lambda gen, _shelly_id, mac: refuse_other(dev, gen, mac)
        )

    async def _verify_unchanged(self, device_id: str, dev: Device) -> None:
        """Pre-check of an installation: the device at the address is the checked one
        (MAC address and generation, compared at its /shelly answer before any credentials
        are sent) and still runs the checked build; ShellyError (DEVICE_CHANGED) otherwise.
        Once the device refused a sign-in in this installation, no credentials are sent
        (_poll_auth)."""
        try:
            current = await self._device_info(dev, self._poll_auth(device_id))
        except OtherDeviceError:
            raise ShellyError(DEVICE_CHANGED) from None
        if current["mac"] != dev.get("mac") or current["build"] != dev.get("pending_build"):
            raise ShellyError(DEVICE_CHANGED)

    # ------------------------------------------------------------------------- Steps and weak Wi-Fi

    def _set_step(self, device_id: str, step: str, usual: float | None = None, give_up: float | None = None) -> None:
        """The installation of device_id enters step (one of INSTALL_STEPS). usual:
        longer = late (default STEP_USUAL_S); give_up: when the app reports an error
        (None: no fixed limit). The Wi-Fi signal, the connection losses, a restart the
        app asked for but did not see and the second pass of a two-step update stay
        with the installation, and so do a sign-in the device refused after the update
        command (signin_refused: no further signed request) and a restart sent in this
        installation (restarted: never a second one; restart_required: it was sent because
        the device reported a pending restart; not_committed: it was sent because the device
        refused the update command until it commits its firmware)."""
        now = time.monotonic()
        before = self.install_steps.get(device_id) or {}
        self.install_steps[device_id] = {
            "step": step,
            "since": now,
            "quiet": now,  # last sign of life within the step (progress, answer)
            "usual": usual if usual is not None else STEP_USUAL_S[step],
            "give_up": give_up,
            "attempt": None,
            "rssi": before.get("rssi"),
            "losses": before.get("losses", 0),
            "restart_unseen": before.get("restart_unseen", False),
            "second_pass": before.get("second_pass", False),
            "signin_refused": before.get("signin_refused", False),
            "restarted": before.get("restarted", False),
            "restart_required": before.get("restart_required", False),
            "not_committed": before.get("not_committed", False),
        }

    def _update_step(self, device_id: str, **fields: Any) -> None:
        """Change fields of the running step (nothing if no step is set)."""
        step = self.install_steps.get(device_id)
        if step is not None:
            step.update(fields)

    def install_step_view(self, device_id: str) -> dict[str, Any] | None:
        """The running step for the status pill and its tooltip, or None: {"step",
        "n", "of" (position in INSTALL_STEPS), "seconds" (quiet time: since the last
        progress or answer, else the start of the step), "usual", "late", "give_up",
        "attempt", "attempts", "rssi", "second_pass" (the device installs the update a
        second time: two-step update)}. Not stored – only while the installation runs."""
        step = self.install_steps.get(device_id)
        if step is None:
            return None
        quiet = int(time.monotonic() - step["quiet"])
        attempt = step["attempt"]
        return {
            "step": step["step"],
            "n": INSTALL_STEPS.index(step["step"]) + 1,
            "of": len(INSTALL_STEPS),
            "seconds": quiet,
            "usual": step["usual"],
            "late": quiet >= step["usual"] or (attempt or 1) > 1,
            "give_up": step["give_up"],
            "attempt": attempt,
            "attempts": PRECHECK_ATTEMPTS if attempt else None,
            "rssi": step["rssi"],
            "second_pass": step["second_pass"],
        }

    def _weak(self, device_id: str) -> int | None:
        """The Wi-Fi signal read at the start of the installation if it is weak, else None."""
        rssi = (self.install_steps.get(device_id) or {}).get("rssi")
        return rssi if isinstance(rssi, int) and rssi <= WEAK_RSSI else None

    def _stall_limit(self, device_id: str) -> int:
        """Seconds without progress after which a running download counts as stuck:
        longer with a weak Wi-Fi signal."""
        return OTA_STALL_WEAK_S if self._weak(device_id) is not None else OTA_STALL_S

    def _losses_text(self, device_id: str) -> str | None:
        """Hint line of a confirmed installation whose connection was lost (counted per gap of
        unanswered attempts before the update command), else None."""
        losses = (self.install_steps.get(device_id) or {}).get("losses", 0)
        if not losses:
            return None
        weak = self._weak(device_id)
        times = "once" if losses == 1 else f"{losses} times"
        signal = f" (weak Wi-Fi: {weak} dBm)" if weak is not None else ""
        return f"Connection to the Shelly lost {times} while waiting – tried again{signal}"

    def _signin_refused(self, device_id: str) -> bool:
        """True once the device refused or blocked a sign-in in the running installation –
        after the update command, or while the app waited for it after a restart before the
        command (_restarted_since; the field then holds the text of the refusal): no further
        signed request goes to it in this installation."""
        return bool((self.install_steps.get(device_id) or {}).get("signin_refused"))

    def _refused_after_command(self, device_id: str, dev: Device, what: str, err: AuthError) -> None:
        """A read after the update command met a refused or blocked sign-in (err): the
        accepted installation goes on (an unknown value), and no further signed request
        goes to the device in this installation – one more would count as one more failed
        attempt on the device."""
        log.info("%s: %s not read after the update command – %s; no further signed request in this installation",
                 dev.get("name"), what, error_text(err, 120) or type(err).__name__)
        self._update_step(device_id, signin_refused=True)

    def _poll_auth(self, device_id: str) -> Callable[[int], DeviceAuth | None]:
        """Credentials lookup for the identity reads of an installation (the pre-check and the
        version queries after the update command; /shelly needs none, see shelly.device_info):
        none once a sign-in was refused in this installation."""
        if self._signin_refused(device_id):
            return lambda _gen: None
        return self._auth_for(device_id)

    async def _read_link(self, device_id: str, dev: Device, sent: bool = False) -> dict[str, int | bool | None]:
        """Running time, Wi-Fi signal and pending restart of the device ({} if it cannot be read in
        LINK_TIMEOUT_S – all three are optional). A refused or blocked sign-in (AuthError)
        before the update command (sent False) is raised: the command would be refused
        the same way, and one more signed request counts as one more failed attempt on
        the device; a sign-in refused while the device restarted before the command
        (_signin_refused, with the device's answer) is raised again without a request. After
        the command (sent True) it is an unknown running time ({}): the accepted
        installation goes on, and no further signed request is sent in this installation
        (_signin_refused; nothing is read then either)."""
        if self._signin_refused(device_id):
            if not sent:
                refused = self.install_steps[device_id]["signin_refused"]  # the text of the refusal
                raise AuthError(refused if isinstance(refused, str) else "The Shelly rejected the password")
            return {}
        try:
            async with asyncio.timeout(LINK_TIMEOUT_S):
                return await shelly.link_status(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        except AuthError as err:
            if not sent:
                raise
            self._refused_after_command(device_id, dev, "running time", err)
            return {}
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            log.debug("%s: running time and Wi-Fi signal not read: %s", dev.get("name"), err)
            return {}

    async def _command_update(
        self, device_id: str, dev: Device, url: str, auth: DeviceAuth | None, ota: dict[str, Any]
    ) -> asyncio.Task[None] | None:
        """Step "precheck": pre-check (_verify_unchanged) and update command, tolerant of
        a weak Wi-Fi. While the Shelly does not answer (time-out, connection error) both
        are tried again, up to PRECHECK_ATTEMPTS attempts within PRECHECK_WINDOW_S; a
        refusal of the device is raised at once and never retried, except a first
        UPDATE_NOT_COMMITTED (see below). The command is sent again only if it surely never
        left (no connection); without an answer to a sent command the installation waits
        for the device as usual (never a second command).

        After the first answer the Wi-Fi signal is read (longer download tolerance when
        it is weak). After an answer that followed unanswered attempts, the running time
        tells a restart of the device (it runs shorter than the time since its last
        answer) from a lost connection: a restart stops the installation, a lost
        connection is counted for the hint line of the result. Only the pre-check is
        bounded by the window; a command on its way is never cut off.

        A Gen2+ device that reports a pending restart in that same read
        (sys.restart_required) is restarted before the update command, once per
        installation (_restart_required, like Restart & install): the step "restart",
        then the pre-check runs again with a new window, and the link is read again at its
        first answer (_after_answer: a refused sign-in stops the installation before the
        command). Not back within RESTART_WAIT_S: nothing is installed.

        A Gen2+ device that refuses the command until it commits its running firmware
        (UPDATE_NOT_COMMITTED, update and downgrade) and was not restarted in this
        installation yet is restarted the same way (_restart_not_committed). Once it is
        back, the pre-check and the link read run once more without a retry window
        (_precheck_after_restart: still the approved device and build, no refused sign-in);
        then the command is sent once more. Any error there, any refusal of that second
        command (_send_update) and a connection error of it are raised: never a third
        command. Returns the OTA event reader (Gen2+ WebSocket) or None (HTTP: the version
        is polled)."""
        self._set_step(device_id, "precheck", give_up=PRECHECK_WINDOW_S)
        started = time.monotonic()
        last_alive = started  # last answer of the device (before the first one: the start of the step)
        missed = False  # unanswered attempts since the last answer
        linked = False  # running time and signal read after the first answer
        attempt = 0
        while True:
            attempt += 1
            self._update_step(device_id, attempt=attempt)
            try:
                left = max(PRECHECK_PAUSE_S, PRECHECK_WINDOW_S - (time.monotonic() - started))
                async with asyncio.timeout(left):
                    await self._verify_unchanged(device_id, dev)
                answered = time.monotonic()
                self._update_step(device_id, quiet=answered)
                restart = False  # the device waits for a restart (read with the running time)
                if missed or not linked:
                    restart = await self._after_answer(device_id, dev, last_alive if missed else None)
                last_alive, missed, linked = answered, False, True
                if not restart:
                    return await self._send_update(device_id, dev, url, auth, ota)
            except _NotCommitted as err:
                # Outside the retries: an error of the restart or of the check after it stops the
                # installation; then the command is sent exactly once more (restarted now: no
                # further restart)
                await self._restart_not_committed(device_id, dev, auth, ota.get("user"), err.refusal)
                self._set_step(device_id, "precheck", give_up=PRECHECK_WINDOW_S)
                await self._precheck_after_restart(device_id, dev)
                return await self._send_update(device_id, dev, url, auth, ota)
            except (TimeoutError, aiohttp.ClientError, OSError) as err:
                # No answer, or the command never left: try again while the window lasts
                missed = True
                elapsed = time.monotonic() - started
                log.info("%s: no answer before the update command (attempt %d): %s",
                         dev["name"], attempt, error_text(err, 120) or type(err).__name__)
                if attempt >= PRECHECK_ATTEMPTS or elapsed + PRECHECK_PAUSE_S >= PRECHECK_WINDOW_S:
                    weak = self._weak(device_id)
                    raise ShellyError(
                        f"Connection to the Shelly lost before the update command – no answer in {attempt} "
                        f"attempts within {round(elapsed)} s. Nothing was installed."
                        f"{f' Wi-Fi signal: {weak} dBm (weak).' if weak is not None else ''}"
                    ) from None
                await asyncio.sleep(PRECHECK_PAUSE_S)
                continue
            # Outside the retries: an error of the restart stops the installation (as Restart & install)
            await self._restart_required(device_id, dev, auth, ota.get("user"))
            self._set_step(device_id, "precheck", give_up=PRECHECK_WINDOW_S)
            started = last_alive = time.monotonic()  # a new window for the pre-check after the restart
            attempt, linked = 0, False  # the link is read again: a refused sign-in stops before the command

    async def _send_update(
        self, device_id: str, dev: Device, url: str, auth: DeviceAuth | None, ota: dict[str, Any]
    ) -> asyncio.Task[None] | None:
        """The update command (see _command_update): over the device WebSocket (Gen2+),
        else over HTTP. Returns the OTA event reader or None. A refusal until the Shelly
        restarts (_not_committed) raises _NotCommitted while no restart was sent in this
        installation (the caller restarts the device and calls this once more); after a
        restart it is an error: RESTART_BEFORE_UPDATE for an installation, the device's own
        answer for a downgrade."""
        try:
            reader = await self._update_over_websocket(dev, url, auth, ota) if dev["gen"] >= 2 else None
            if reader is None:
                await self._update_over_http(dev, url, auth)
        except shelly.DeviceError as err:
            if not self._not_committed(dev, err):
                raise
            if not (self.install_steps.get(device_id) or {}).get("restarted"):
                log.info("%s: update command refused until the Shelly restarts (%s) – restarting it", dev["name"], err)
                raise _NotCommitted(err) from None
            log.info("%s: update command refused until the Shelly restarts (%s)", dev["name"], err)
            if dev.get("downgrade"):
                raise
            raise ShellyError(RESTART_BEFORE_UPDATE) from None
        return reader

    async def _restart_required(
        self, device_id: str, dev: Device, auth: DeviceAuth | None, user: str | None = None
    ) -> None:
        """The device reported a pending restart (sys.restart_required) before the update
        command: restart it and wait until it answers again (_restart_and_wait; not back
        within RESTART_WAIT_S: ShellyError, nothing is installed). Once the restart command
        is sent, the activity log of the installation notes it (field restart_required,
        apart from restarted of Restart & install). user: the approver of the installation
        (see _back_after_restart)."""
        log.info("%s: the Shelly requires a restart – restarting it before the update command", dev["name"])
        await self._restart_noted(device_id, dev, auth, "restart_required", user)

    async def _restart_not_committed(
        self,
        device_id: str,
        dev: Device,
        auth: DeviceAuth | None,
        user: str | None = None,
        refusal: DeviceError | None = None,
    ) -> None:
        """The device refused the update command until it commits its running firmware
        (UPDATE_NOT_COMMITTED): restart it and wait until it answers again (_restart_and_wait;
        not back within RESTART_WAIT_S: ShellyError, nothing is installed). Once the restart
        command is sent, the activity log of the installation notes it (field not_committed).
        A restart the wait did not see (restart_unseen: the device kept answering) must still
        be seen before the command is sent once more (_await_unseen_restart): the device
        refuses the command until it has restarted. user: the approver of the installation
        (see _back_after_restart); refusal: the device's answer to the refused command."""
        log.info("%s: the Shelly has not committed its firmware – restarting it before the update command", dev["name"])
        await self._restart_noted(device_id, dev, auth, "not_committed", user)
        await self._await_unseen_restart(device_id, dev, refusal)

    async def _await_unseen_restart(
        self, device_id: str, dev: Device, refusal: DeviceError | None = None
    ) -> None:
        """After the restart for UPDATE_NOT_COMMITTED: when the wait did not see the restart
        (restart_unseen, the device kept answering for RESTART_DOWN_S), read the running time
        of the device every RESTART_POLL_S until it is shorter than the time since the restart
        command (restart_at): the restart happened, restart_unseen is cleared and a recorded
        removal of its certificate is dropped (_removal_not_taken). No answer, or a
        sign-in block (AuthBlockedError, HTTP 429), means waiting on; a refused sign-in is
        raised (one more signed request would count as one more failed attempt), and so is a
        certificate error. A device that reports no running time cannot tell: the command is
        sent once more as before. Not seen within RESTART_WAIT_S after the restart command:
        ShellyError RESTART_BEFORE_UPDATE – the device would refuse the command again, nothing
        is installed. A downgrade has no "Restart & install": it ends with the device's own
        answer (refusal), or with RESTART_NO_ANSWER when the device did not answer the last
        read. Nothing is read after a sign-in the device refused in the wait already
        (signin_refused: the link read of _precheck_after_restart raises it without a request)."""
        step = self.install_steps.get(device_id) or {}
        started = step.get("restart_at")
        if not step.get("restart_unseen") or self._signin_refused(device_id) or not isinstance(started, float):
            return
        log.info("%s: waiting for the restart before the update command is sent once more", dev["name"])
        answered = True  # it answered until now (restart_unseen); then the result of the last read
        while True:
            if time.monotonic() - started >= RESTART_WAIT_S:
                log.info("%s: no restart seen within %d s after the restart command", dev["name"], RESTART_WAIT_S)
                if dev.get("downgrade") and not answered:
                    raise ShellyError(RESTART_NO_ANSWER)
                if dev.get("downgrade") and refusal is not None:
                    raise refusal
                raise ShellyError(RESTART_BEFORE_UPDATE)
            await asyncio.sleep(RESTART_POLL_S)
            try:
                async with asyncio.timeout(LINK_TIMEOUT_S):
                    status = await shelly.link_status(
                        self.session, dev["gen"], dev["origin"], self._auth(device_id, dev)
                    )
            except CERTIFICATE_ERRORS:
                raise
            except AuthBlockedError:
                answered = True
                continue  # sign-ins blocked for a moment: wait on
            except AuthError:
                raise
            except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
                answered = False
                continue  # going down or starting: wait on
            answered = True
            uptime = status.get("uptime")
            if uptime is None:
                return
            if uptime + RESTART_UPTIME_MARGIN_S < time.monotonic() - started:
                self._update_step(device_id, restart_unseen=False)
                self._removal_not_taken(dev)
                log.info("%s: the restart before the update command happened now", dev["name"])
                return

    async def _restart_noted(
        self, device_id: str, dev: Device, auth: DeviceAuth | None, field: str, user: str | None = None
    ) -> None:
        """Restart the device before the update command (_restart_and_wait) and, once the
        restart command is sent (also when the device is not back in time), mark the
        installation with field (restart_required or not_committed: its log note). user: the
        approver of the installation (see _back_after_restart)."""
        try:
            await self._restart_and_wait(device_id, dev, auth, user)
        finally:
            if (self.install_steps.get(device_id) or {}).get("restarted"):
                self._update_step(device_id, **{field: True})

    @staticmethod
    def _not_committed(dev: Device, err: shelly.DeviceError) -> bool:
        """The update command of a Gen2+ device (update or downgrade) was refused until the
        Shelly restarts: code UPDATE_NOT_COMMITTED with a message that names the commit."""
        return dev["gen"] >= 2 and err.code == UPDATE_NOT_COMMITTED and "commit" in err.detail.lower()

    async def _precheck_after_restart(self, device_id: str, dev: Device) -> None:
        """Before the update command is sent once more after the restart for
        UPDATE_NOT_COMMITTED: one pre-check (_verify_unchanged: same device, still the
        approved build; DEVICE_CHANGED otherwise) and one link read (_after_answer: a refused
        or blocked sign-in is raised, also one already refused during the restart wait,
        without a further request). No retry window: no answer is a ShellyError, and
        nothing is installed. The restart was seen by now (the wait of _restart_and_wait, or
        _await_unseen_restart of _restart_not_committed for a restart_unseen) unless the
        device reports no running time."""
        try:
            await self._verify_unchanged(device_id, dev)
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.info("%s: no answer before the update command after the restart: %s",
                     dev["name"], error_text(err, 120) or type(err).__name__)
            raise ShellyError(
                "Connection to the Shelly lost before the update command – nothing was installed"
            ) from None
        self._update_step(device_id, quiet=time.monotonic())
        await self._after_answer(device_id, dev, None)

    async def _after_answer(self, device_id: str, dev: Device, last_alive: float | None) -> bool:
        """The device answered the pre-check: read its running time and Wi-Fi signal
        once, and after unanswered attempts (last_alive: time of its answer before them,
        or the start of the step) decide between a lost connection (counted) and a
        restart (ShellyError: nothing is installed) – it restarted if it runs shorter
        than the time since last_alive. Restart & install: a restart the app asked for
        but did not see (the device kept answering) is the expected one, once.

        Returns True if the same read reports a pending restart (Gen2+
        sys.restart_required) and no restart was sent in this installation yet: the
        caller restarts the device before the update command."""
        link = await self._read_link(device_id, dev)
        if link.get("rssi") is not None:
            self._update_step(device_id, rssi=link["rssi"])
        step = self.install_steps.get(device_id) or {}
        required = link.get("restart_required") is True and not step.get("restarted")
        if last_alive is None:
            return required
        uptime = link.get("uptime")
        if uptime is not None and uptime < time.monotonic() - last_alive:
            if step.get("restart_unseen"):
                step["restart_unseen"] = False
                log.info("%s: the restart before the installation happened now", dev["name"])
                return required
            raise ShellyError(
                f"The Shelly restarted unexpectedly before the update command (running for {uptime} s). "
                "Nothing was installed."
            )
        if step:
            step["losses"] += 1
        return required

    async def _update_over_http(self, dev: Device, url: str, auth: DeviceAuth | None) -> None:
        """Update command over HTTP (Gen1, or Gen2+ without a usable WebSocket). A
        connection that was never made – refused, unreachable, or not made within the
        connection limit (ConnectionTimeoutError) – raises (the command did not leave: it
        may be sent again); without an answer to a sent command the device may update
        anyway – the installation then waits for it and the command is never sent twice."""
        try:
            await shelly.trigger_update(self.session, dev["gen"], dev["origin"], url, auth)
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.warning("%s: no answer to the update command (%s) – waiting for the device",
                        dev["name"], error_text(err, 120) or type(err).__name__)

    async def _restart_and_wait(
        self, device_id: str, dev: Device, auth: DeviceAuth | None, user: str | None = None
    ) -> None:
        """Restart the device and wait until it answers again. A device that still
        answers after the restart command (slow shutdown) is queried every
        RESTART_DOWN_POLL_S until it stops answering – an answer before that is not
        taken as "back". If it never stops answering within RESTART_DOWN_S, the
        restart was too short to see and the installation goes on. After it went
        down, /shelly is polled every RESTART_POLL_S; ShellyError if it does not
        answer within RESTART_WAIT_S after the restart command – nothing is
        installed then. The installation is marked restarted (never a second restart
        in it; restart_at: the time of the command) once the command may have reached
        the device: only a connection that was never made (refused, unreachable, not
        made within its limit: aiohttp ClientConnectorError, ConnectionTimeoutError) is
        raised as not sent; without an answer (time-out, lost connection) the device may
        restart anyway, so the wait decides. An answer of the device that refuses the
        command (ShellyError: refused sign-in, device error) is raised: it does not
        restart. user: the approver of the installation (see _back_after_restart)."""
        dev["message"] = "Restarting the device before the installation"
        self._set_step(device_id, "restart", give_up=RESTART_WAIT_S)
        started = time.monotonic()
        try:
            await shelly.restart(self.session, dev["gen"], dev["origin"], auth)
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.info("%s: no answer to the restart command (%s) – waiting for the device",
                     dev["name"], error_text(err, 120) or type(err).__name__)  # fmt: skip
        self._update_step(device_id, restarted=True, restart_at=started)
        if not await self._back_after_restart(device_id, dev, started, user):
            raise ShellyError(RESTART_NO_ANSWER)

    async def _back_after_restart(
        self, device_id: str, dev: Device, started: float, user: str | None = None
    ) -> bool:
        """Wait after a restart command sent at started (monotonic) until the device
        answers again (see _restart_and_wait). False if it did not answer within
        RESTART_WAIT_S. A certificate error (CERTIFICATE_ERRORS) is raised: the device
        is back, with a certificate that needs a review. Another Shelly at the address
        (OtherDeviceError at its /shelly answer, see _device_info) counts as no answer of
        the device: nothing more is sent to it. A device that restarts between two queries
        (no pause seen) is back as soon as its running time (shelly.link_status uptime) is
        shorter than the time since the command; RESTART_DOWN_S is the last resort when
        it reports none.

        An installation (user: its approver) of a device at an https origin whose HTTPS
        went off with the restart is switched back to http only when a confirmed removal of
        its pinned certificate taken without a restart is recorded (_removal_pending): port
        443 refusing while the same device answers GET /shelly over plain HTTP at its IP
        (_http_same_device), CERT_HTTP_SEEN polls in a row, switches it back to http like
        after a removal (_removed_to_http, logged back_to_http with the approver) – the
        installation goes on over http. Without that record, and without user (the restart
        from the device row), nothing is switched: a pinned device never falls back to http
        on its own, the wait ends without an answer and the next check marks HTTPS off for
        the "Back to HTTP" dialog. A device back over HTTPS has kept its pinned certificate
        only if its running time confirms the restart (_restarted_since): a recorded removal is
        dropped then. A missed answer alone may be a weak Wi-Fi, so the record stays."""
        went_down, ask_uptime, http_seen = False, True, 0
        await asyncio.sleep(RESTART_SETTLE_S)
        while True:
            try:
                await self._device_info(dev, self._auth_for(device_id))
                if went_down:
                    recorded = dev.get(CERT_REMOVAL_PENDING) is not None  # read only then: a signed request more
                    if recorded and ask_uptime and await self._restarted_since(device_id, dev, started):
                        self._removal_not_taken(dev)
                    return True
                if ask_uptime:
                    restarted = await self._restarted_since(device_id, dev, started)
                    if restarted:
                        self._removal_not_taken(dev)
                        return True
                    ask_uptime = restarted is not None  # refused sign-in: no further signed request
                if time.monotonic() - started >= RESTART_DOWN_S:
                    log.info("%s: no pause seen after the restart command", dev["name"])
                    self._update_step(device_id, restart_unseen=True)  # Restart & install: it may still come
                    return True
            except CERTIFICATE_ERRORS:
                raise
            except (TimeoutError, ShellyError, aiohttp.ClientError, OSError):
                went_down = True
                http_seen = http_seen + 1 if await self._https_went_off(dev, user) else 0
                if http_seen >= CERT_HTTP_SEEN and user is not None:
                    log.info("%s: HTTPS is off after the restart – the same device answers over HTTP", dev["name"])
                    self._removed_to_http(dev, user, BACK_REASON_INSTALL)
                    continue  # asked again at once over http
                if time.monotonic() - started >= RESTART_WAIT_S:
                    return False
            await asyncio.sleep(RESTART_POLL_S if went_down else RESTART_DOWN_POLL_S)

    async def _https_went_off(self, dev: Device, user: str | None) -> bool:
        """While waiting after a restart of an installation (user given): is the device at
        an https origin, with a confirmed removal of its certificate recorded
        (_removal_pending), refusing port 443 (connection or TLS handshake refused) while the
        same device answers over plain HTTP at its IP (_http_same_device)? Nothing is sent
        but the TLS handshake and an unsigned GET /shelly; False for any other device (no
        request at all then)."""
        origin = str(dev.get("origin") or "")
        ip = shelly_net.origin_ip(origin)
        if user is None or not is_https(origin) or not ip or not self._removal_pending(dev):
            return False
        _info, refused = await self._read_presented(ip)
        return refused and await self._http_same_device(dev)

    @staticmethod
    def _removal_pending(dev: Device) -> bool:
        """Whether a removal of the device's certificate taken without a restart is recorded
        (CERT_REMOVAL_PENDING) for the pin it has now: confirmed by the user in the removal
        job and not completed yet (the device still holds the pin)."""
        marker, pin = dev.get(CERT_REMOVAL_PENDING), dev.get("tls")
        return valid_https_on(marker) and valid_pin(pin) and marker["sha256"] == pin["sha256"]

    def _removal_not_taken(self, dev: Device) -> None:
        """The device answered over its pinned HTTPS origin after a confirmed restart: the
        certificate whose removal was recorded is still there, so the record is dropped
        (saved)."""
        if dev.pop(CERT_REMOVAL_PENDING, None) is not None:
            log.info("%s: the certificate is still there after the restart – the removal is no longer pending",
                     dev.get("name"))  # fmt: skip
            self.save()

    async def _restarted_since(self, device_id: str, dev: Device, started: float) -> bool | None:
        """Whether the device, which has just answered with its identity, has started again
        since started (monotonic): its running time is shorter than the time passed since
        then. A request that gets no answer is raised (the device is going down); False
        when the device reports no running time or refuses the request in another way, and
        while it blocks sign-ins for a moment (AuthBlockedError, HTTP 429: the wait goes on,
        bounded by RESTART_WAIT_S / RESTART_DOWN_S of the caller); None after a refused
        sign-in (AuthError): the caller asks no more, and a running installation sends no
        further signed request (signin_refused: the link read before its update command stops
        it, see _read_link)."""
        try:
            status = await shelly.link_status(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        except CERTIFICATE_ERRORS:
            raise
        except AuthBlockedError as err:
            log.info("%s: sign-ins blocked while waiting after the restart (%s) – waiting on",
                     dev.get("name"), error_text(err, 120) or type(err).__name__)  # fmt: skip
            return False
        except AuthError as err:
            if device_id in self.install_steps:
                log.info("%s: sign-in refused while waiting after the restart (%s) – no further signed request",
                         dev.get("name"), error_text(err, 120) or type(err).__name__)
                self._update_step(device_id, signin_refused=str(err) or "The Shelly rejected the password")
            return None
        except ShellyError:
            return False
        uptime = status["uptime"]
        # The uptime is in whole seconds and the device restarts only after a short delay of
        # its own: a margin keeps a device that booted just before the command from counting
        return uptime is not None and uptime + RESTART_UPTIME_MARGIN_S < time.monotonic() - started

    async def restart_watched(self, device_id: str) -> None:
        """Restart from the device row: send the command (an error is raised for the
        dialog). From the command on the device is restarting (row "Restarting", a check
        waits for its end, see restart_end) until it answers again – see watch_restart, run
        in the background by the caller. The command is sent here, not by restart_device:
        _settings_device refuses a device that is restarting. Another Shelly at the address of
        the device is refused before the command (_known_device: only its /shelly answer is
        read); the device is not restarting then."""
        dev = self._settings_device(device_id)
        self.restarting[device_id] = asyncio.Event()  # no await before: nothing starts in between
        try:
            await self._known_device(device_id, dev)
            await shelly.restart(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        except BaseException:
            self._restart_ended(device_id)
            raise
        log.info("%s: restart requested", dev.get("name"))

    def _restart_ended(self, device_id: str) -> None:
        """The restart of the device from the app has ended: a waiting check goes on."""
        ended = self.restarting.pop(device_id, None)
        if ended is not None:
            ended.set()

    async def watch_restart(self, device_id: str) -> None:
        """Wait for the device after restart_watched; back in time or not, the restart has
        ended then. Back in time: the row shows its status from before again. No answer
        within RESTART_WAIT_S: the device shows the error (the next check replaces it). Back
        with a certificate that needs a review: the device shows that error (it answered,
        so it is not "not reachable"; an error of the device itself, marker device_failed) and the
        presented certificate is kept."""
        started = time.monotonic()
        dev = self.devices.get(device_id)
        try:
            if dev is not None and not await self._back_after_restart(device_id, dev, started):
                log.warning("%s: no answer within %d s after the restart", dev.get("name"), RESTART_WAIT_S)
                dev.update(status=STATUS_ERROR, error_level="error", unreachable=True,
                           message=f"No answer from the Shelly within {RESTART_WAIT_S} s after the restart")
                self.save()
        except CERTIFICATE_ERRORS as err:
            if dev is not None:
                log.warning("%s: after the restart: %s", dev.get("name"), err)
                await self._note_certificate(dev, err)
                dev.update(status=STATUS_ERROR, error_level="error", unreachable=False, device_failed=True,
                           message=error_text(err, 500))
                self.save()
        finally:
            self._restart_ended(device_id)

    # ------------------------------------------------------- HTTPS certificate of a Shelly (made by this app)

    def reserve_certificate(self, device_id: str, kind: str, user: str) -> None:
        """Set up (CERT_SETUP), replace (CERT_REPLACE) or remove (CERT_REMOVE) the HTTPS
        certificate of the device: check the request and reserve it synchronously (one job
        app-wide; the device counts as restarting from now on: the row shows "Restarting",
        checks, installations and restores wait or are refused as for a restart from the
        app), run_certificate_job does the work in the background. Refused (ShellyError)
        while another job runs (CERT_JOB_RUNNING), when the certificate state of the device
        does not fit the kind (CERT_STATE_MOVED: setup needs an http origin, replace and
        remove a trusted certificate), when it is not offered for the device
        (CERT_NOT_SUPPORTED, see cert_offer) or while cert_blocker names a reason. ValueError
        for an unknown kind."""
        if kind not in CERT_KINDS:
            raise ValueError("Unknown certificate action")
        dev = self.devices.get(device_id)
        if dev is None:
            raise ShellyError(CERT_SKIP_UNKNOWN)
        job = self.cert_job
        if job is not None and not job["finished"]:
            raise ShellyError(CERT_JOB_RUNNING)
        fits = not is_https(dev.get("origin")) if kind == CERT_SETUP else cert_state(dev) == CERT_STATE_TRUSTED
        if not fits:
            raise ShellyError(CERT_STATE_MOVED)
        if self.cert_offer(device_id) != (CERT_OFFER_SETUP if kind == CERT_SETUP else CERT_OFFER_MANAGE):
            raise ShellyError(CERT_NOT_SUPPORTED)
        blocker = self.cert_blocker(device_id)
        if blocker:
            raise ShellyError(blocker)
        self.restarting[device_id] = asyncio.Event()  # no await before: nothing starts in between
        self.cert_job = {
            "id": device_id, "device": dev.get("name"), "kind": kind, **CERT_DEVICE_FIELDS, "finished": False,
            "run": None, "user": user,
        }  # fmt: skip
        if kind == CERT_REMOVE:
            self.cert_job["step"] = CERT_STEP_SEND

    async def run_certificate_job(self) -> None:
        """Carry out the reserved certificate job (see reserve_certificate): _create_certificate
        for setup and replace, _remove_certificate for a removal (_certificate_work). The
        result is kept in cert_job for the dialog until it is closed (clear_cert_job). Every
        failure ends the job with finished true, ok false and the error text; the restart
        hold of the device ends in any case. No check of the device follows by itself."""
        job = self.cert_job
        if job is None or job["finished"] or job.get("run") is not None:
            return
        device_id = job["id"]
        ended = self.restarting.get(device_id) or asyncio.Event()
        try:
            await self._certificate_work(job, device_id, self.devices.get(device_id))
        finally:
            job["finished"] = True
            self._release_certificate_hold(device_id, ended)

    async def _certificate_work(self, job: dict[str, Any], device_id: str, dev: Device | None) -> None:
        """The work of one certificate job on one device (the single job, or one device of a
        run): _create_certificate or _remove_certificate by the kind of job. A failure is
        not raised: it is the error of job (ok stays false; "Device not reachable: …" for a
        connection error; an error no code path expects: unexpected_text, the traceback in
        the app log), logged in the app log, and a certificate that needs a review is kept
        (_note_certificate)."""
        try:
            if dev is None:
                raise ShellyError(CERT_SKIP_UNKNOWN)
            if job["kind"] == CERT_REMOVE:
                await self._remove_certificate(device_id, dev, job)
            else:
                await self._create_certificate(device_id, dev, job)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            if dev is not None:
                await self._note_certificate(dev, err)
            text = error_text(err, 300) or type(err).__name__
            job["error"] = f"Device not reachable: {text}" if unreachable(err) else text
            log.warning("%s: certificate (%s) failed: %s", job["device"], job["kind"], job["error"])
        except Exception as err:
            log.exception("%s: unexpected error of the certificate job (%s)", job["device"], job["kind"])
            job["error"] = unexpected_text(err)

    def _release_certificate_hold(self, device_id: str, ended: asyncio.Event) -> None:
        """End the restart hold (restarting) a certificate job set for the device: removed
        only while it is still this hold (ended), and set, so a check waiting for it goes on."""
        if self.restarting.get(device_id) is ended:
            del self.restarting[device_id]
        ended.set()

    def reserve_certificate_run(self, device_ids: object, user: str) -> list[str]:
        """Set up a certificate (CERT_SETUP) on several devices, one after the other
        (run_certificate_run does the work in the background): device_ids must be a list of
        1 to CERT_RUN_MAX IDs of known devices (else ValueError; duplicates are dropped, the
        order stays). Refused (ShellyError CERT_JOB_RUNNING) while a certificate job runs; a
        finished one not closed yet is replaced. Only the run is reserved here: each device
        is checked at its turn (see _certificate_run_turn), so nothing else is held up front.

        cert_job then describes the running device with the fields of a single job (id,
        device, kind "setup", step, ok, error, sha256, not_before, not_after, after) – the
        first device until the run starts – plus "run": {"total", "index" (1-based, the
        running device), "pending" [{"id", "name"}] (the devices after it), "results"
        [{"id", "name", "result" (CERT_RUN_OK / CERT_RUN_ERROR / CERT_RUN_SKIPPED), "message",
        "sha256" (full fingerprint or None), "not_before", "not_after", "sent"}]}; finished
        once every device has its result. Returns the IDs of the run."""
        if not isinstance(device_ids, list) or not 1 <= len(device_ids) <= CERT_RUN_MAX:
            raise ValueError("Choose at least one device")
        if not all(isinstance(device_id, str) and device_id in self.devices for device_id in device_ids):
            raise ValueError("Choose at least one device")
        chosen: list[str] = list(dict.fromkeys(device_ids))
        job = self.cert_job
        if job is not None and not job["finished"]:
            raise ShellyError(CERT_JOB_RUNNING)
        devices = [{"id": device_id, "name": self.devices[device_id].get("name")} for device_id in chosen]
        first = devices[0]
        self.cert_job = {
            "id": first["id"], "device": first["name"], "kind": CERT_SETUP, **CERT_DEVICE_FIELDS, "finished": False,
            "run": {"total": len(devices), "index": 1, "pending": devices[1:], "results": []}, "user": user,
        }  # fmt: skip
        self.cert_run_ended = asyncio.Event()  # a full check waits for the end of the run
        log.info("Certificate set-up on %d device(s) requested by %s", len(devices), user)
        return chosen

    async def run_certificate_run(self) -> None:
        """Carry out the reserved run (see reserve_certificate_run): the devices one after the
        other (_certificate_run_turn: each with its own key and certificate, its restart and
        its log entries like a single set-up). An error of one device is its result, the run
        goes on with the next; finished is set once all are done (also when the run is
        cancelled: the devices not reached keep no result). A full check started meanwhile
        waits for that end (cert_run_ended)."""
        job = self.cert_job
        if job is None or job["finished"] or job.get("run") is None:
            return
        run = job["run"]
        try:
            while True:
                await self._certificate_run_turn(job, run)
                if not run["pending"]:
                    break
                following = run["pending"].pop(0)  # no await until its fields are set: one consistent view
                job.update(id=following["id"], device=following["name"], **CERT_DEVICE_FIELDS)
                run["index"] += 1
        finally:
            job["finished"] = True
            if self.cert_run_ended is not None:
                self.cert_run_ended.set()
                self.cert_run_ended = None

    async def _certificate_run_turn(self, job: dict[str, Any], run: dict[str, Any]) -> None:
        """The turn of the running device of a run (job["id"]): skipped with the reason when it
        is unknown now (CERT_SKIP_UNKNOWN), reached over HTTPS already (CERT_SKIP_HTTPS), no
        set-up is offered for it (CERT_NOT_SUPPORTED, see cert_offer), it was asleep, not
        reachable or had an error of the device itself at its last check (HEALTH_BLOCK_TEXTS of health_blocker: no
        request goes to it) or cert_blocker names a reason other than the run itself
        (_run_blocker); else held as restarting while
        _certificate_work sets up its certificate. Its result is appended to run["results"]:
        ok with the fingerprint and the validity, or the error with them when the certificate
        was sent (sent: job sha256 set after the upload) – never a key."""
        device_id = job["id"]
        dev = self.devices.get(device_id)
        name = dev.get("name") if dev is not None else job["device"]
        skipped: str | None
        if dev is None:
            skipped = CERT_SKIP_UNKNOWN
        elif is_https(dev.get("origin")):
            skipped = CERT_SKIP_HTTPS
        elif self.cert_offer(device_id) != CERT_OFFER_SETUP:
            skipped = CERT_NOT_SUPPORTED
        elif health := self.health_blocker(device_id):
            skipped = HEALTH_BLOCK_TEXTS[health]
        else:
            skipped = self._run_blocker(device_id)
        if skipped is not None:
            log.info("%s: certificate set-up skipped: %s", name, skipped)
            job["error"] = skipped
            run["results"].append({
                "id": device_id, "name": name, "result": CERT_RUN_SKIPPED, "message": skipped, "sha256": None,
                "not_before": None, "not_after": None, "sent": False,
            })  # fmt: skip
            return
        ended = self.restarting[device_id] = asyncio.Event()  # no await since the blocker: nothing starts between
        try:
            await self._certificate_work(job, device_id, dev)
        finally:
            self._release_certificate_hold(device_id, ended)
        sent = job["sha256"] is not None
        run["results"].append({
            "id": device_id, "name": name, "result": CERT_RUN_OK if job["ok"] else CERT_RUN_ERROR,
            "message": "" if job["ok"] else str(job["error"] or ""), "sha256": job["sha256"],
            "not_before": job["not_before"] if sent else None, "not_after": job["not_after"] if sent else None,
            "sent": sent,
        })  # fmt: skip

    def _run_blocker(self, device_id: str) -> str | None:
        """cert_blocker of a device of the running run without the run itself (its job would
        name CERT_JOB_RUNNING for every device) and without a full check that is only reserved
        and waits for the end of the run (Checks.scan; a check that runs holds the lock): asked
        with no job and no such reservation for that moment, without an await, so nothing else
        sees the gap."""
        job, self.cert_job = self.cert_job, None
        progress = self.progress
        if not self.lock.locked():
            self.progress = None
        try:
            return self.cert_blocker(device_id)
        finally:
            self.cert_job, self.progress = job, progress

    def cert_job_view(self) -> dict[str, Any] | None:
        """The running or last certificate job or run for its dialog (public_state "cert_job";
        no user name, never a key)."""
        job = self.cert_job
        return None if job is None else {k: v for k, v in job.items() if k != "user"}

    def clear_cert_job(self) -> None:
        """The dialog showed the result of the finished certificate job: forget it (a running
        job stays)."""
        if self.cert_job is not None and self.cert_job["finished"]:
            self.cert_job = None

    async def _cert_target(self, device_id: str, dev: Device) -> DeviceAuth | None:
        """Credentials for the requests of a certificate job, after the device answered as
        itself: another Shelly at its address is refused at its /shelly answer (refuse_other,
        before any credentials), a device that asks for a password while none is stored is
        refused with PASSWORD_NEEDED before anything is sent, and the device must still
        report Gen2+ with firmware 2.0 or later (else CERT_NOT_SUPPORTED)."""
        origin, auth_for = str(dev["origin"]), self._auth_for(device_id)
        info = await shelly.device_info(
            self.session, origin, auth_for, lambda gen, _id, mac: refuse_other(dev, gen, mac)
        )
        self._pin_accepted(dev)
        auth = self._auth(device_id, dev)
        if info.get("auth_enabled") is True and auth is None:
            raise AuthError(PASSWORD_NEEDED)
        if not certificate_firmware(info.get("gen"), info.get("version")):
            raise ShellyError(CERT_NOT_SUPPORTED)
        return auth

    async def _cert_restart(self, dev: Device, auth: DeviceAuth | None) -> float:
        """Shelly.Reboot after a certificate upload or removal; returns the time it was sent
        (monotonic). A connection that was never made is raised (the device does not
        restart); without an answer the device may restart anyway – the wait decides."""
        started = time.monotonic()
        try:
            await shelly.restart(self.session, 2, str(dev["origin"]), auth)
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.info("%s: no answer to the restart command (%s) – waiting for the device",
                     dev.get("name"), error_text(err, 120) or type(err).__name__)  # fmt: skip
        return started

    @staticmethod
    async def _read_presented(ip: str) -> tuple[device_tls.CertificateInfo | None, bool]:
        """(certificate the device presents at ip:443 now, or None; True if the connection
        or the TLS handshake was refused – the device answers, but not over HTTPS)."""
        try:
            return await device_tls.read_certificate(ip, HTTPS_PORT), False
        except (ConnectionRefusedError, ConnectionResetError, ssl.SSLError):
            return None, True
        except (TimeoutError, OSError, ValueError):
            return None, False

    async def _certificate_after_restart(
        self, ip: str, sha256: bytes, started: float, old: bytes | None = None
    ) -> device_tls.CertificateInfo | None:
        """Wait after the restart command (started, monotonic) for the certificate the device
        presents at ip:443: the new one (sha256) at once; another one only after the device
        was seen down (no certificate read) or RESTART_DOWN_S passed – before that it is the
        certificate from before the restart. old (replace: the SHA-256 of the pinned
        certificate being replaced) is never taken: a device that presents it has not
        restarted yet (a single missed read does not prove the restart). None if none was
        read within RESTART_WAIT_S (polled like the restart from the app: RESTART_DOWN_POLL_S,
        then RESTART_POLL_S)."""
        went_down = False
        await asyncio.sleep(RESTART_SETTLE_S)
        while True:
            info, _refused = await self._read_presented(ip)
            passed = time.monotonic() - started
            if info is not None and info.sha256 != old and (
                info.sha256 == sha256 or went_down or passed >= RESTART_DOWN_S
            ):
                return info
            went_down = went_down or info is None
            if passed >= RESTART_WAIT_S:
                return None
            await asyncio.sleep(RESTART_POLL_S if went_down else RESTART_DOWN_POLL_S)

    async def _create_certificate(self, device_id: str, dev: Device, job: dict[str, Any]) -> None:
        """Setup or replace: identity and credentials (_cert_target), a new key and
        certificate (device_cert, memory only), upload of both (_upload_certificate – over
        the http origin for a setup, the key sent exactly once; over the pinned https origin
        for a replace; the key is dropped right after it), Shelly.Reboot, the wait for the
        certificate at <ip>:443 (a replaced certificate still presented is not taken) and
        its comparison. Pinned without the trust dialog only when the device presents
        exactly the new certificate and its entry still has the origin the job started with
        (else CERT_SKIP_UNKNOWN / CERT_STATE_MOVED): origin https://<ip>:443, pin {sha256,
        since, at, issuer, created: true} (replacing a former one), tls_seen, https_off,
        new_ip and https_on dropped, registry rebuilt, saved, logged (fingerprint shortened). Otherwise
        nothing is pinned and the origin stays (ShellyError CERT_REJECTED – no restart then –,
        CERT_TIMEOUT or CERT_MISMATCH; a replaced certificate that differs is kept as
        tls_seen).

        Once the upload was taken, job holds the fingerprint (sha256, full) and the validity
        of the certificate sent (ok stays false until the device presents it), so a failure
        after it can still show which certificate the Shelly got. The certificate presented
        before the restart is never taken as the new one: the pinned one of a replace, the
        one of a set-up seen with HTTPS on at the http device (https_on)."""
        replace = job["kind"] == CERT_REPLACE
        origin = str(dev["origin"])
        ip = shelly_net.origin_ip(origin) or ""
        old: bytes | None = None
        if replace and valid_pin(dev.get("tls")):
            old = bytes.fromhex(dev["tls"]["sha256"])
        elif not replace and valid_https_on(dev.get("https_on")):
            old = bytes.fromhex(dev["https_on"]["sha256"])
        auth = await self._cert_target(device_id, dev)
        job["step"] = CERT_STEP_CREATE
        try:
            # In a worker thread: making the key (and loading its library) takes a moment
            made = await asyncio.to_thread(device_cert.create, ip, dev.get("model"))
        except ValueError:
            raise ShellyError("Invalid device address") from None
        sha256, not_before, not_after = made.sha256, made.not_before, made.not_after
        job["step"] = CERT_STEP_SEND
        try:
            await self._upload_certificate(dev, origin, made, auth)
        finally:
            del made  # the private key is not needed any more: no reference stays
        job.update(sha256=fingerprint(sha256.hex()), not_before=not_before, not_after=not_after)
        job["step"] = CERT_STEP_RESTART
        started = await self._cert_restart(dev, auth)
        info = await self._certificate_after_restart(ip, sha256, started, old)
        job["step"] = CERT_STEP_VERIFY
        if info is None:
            raise ShellyError(CERT_TIMEOUT)
        if self.devices.get(device_id) is not dev:  # merged into another entry or removed from the list meanwhile
            raise ShellyError(CERT_SKIP_UNKNOWN)
        if dev.get("origin") != origin:  # the entry got another address meanwhile: nothing is pinned
            raise ShellyError(CERT_STATE_MOVED)
        name = dev.get("name")
        if not hmac.compare_digest(info.sha256, sha256):
            log.warning("%s: the Shelly presents %s after its restart, not the new certificate %s", name,
                        short_fingerprint(info.sha256.hex()), short_fingerprint(sha256.hex()))  # fmt: skip
            if replace:
                self._keep_seen(dev, seen_entry(info))  # shown as changed until the user decides
                self.save()
            raise ShellyError(CERT_MISMATCH)
        now = datetime.datetime.now(self.tz)
        pin: dict[str, Any] = {"sha256": sha256.hex(), "since": now.date().isoformat(), "at": int(now.timestamp())}
        issuer = seen_entry(info)["issuer"]  # clipped like the one of tls_seen
        if issuer:
            pin["issuer"] = issuer
        pin["created"] = True
        dev["origin"] = https_origin(origin)
        dev["tls"] = pin
        for key in ("tls_seen", "https_off", "new_ip", "https_on", CERT_REMOVAL_PENDING):
            dev.pop(key, None)
        self._rebuild_pins()
        self.save()
        short = short_fingerprint(pin["sha256"])
        job.update(ok=True, sha256=fingerprint(pin["sha256"]), not_before=not_before, not_after=not_after)
        user = job["user"]
        log.info("%s: HTTPS certificate %s created and pinned (%s) by %s", name, short, job["kind"], user)
        self.events.add(
            "device", action="certificate_created", device=name, fingerprint=short, replaced=replace or None, user=user
        )

    async def _upload_certificate(
        self, dev: Device, origin: str, made: device_cert.NewCertificate, auth: DeviceAuth | None
    ) -> None:
        """Send the new certificate (shelly.put_server_certificate), then its key
        (shelly.put_server_key: over plain HTTP each piece exactly once). Refusals become
        ShellyError CERT_REJECTED with the device's answer (_refusal_text: never an echo of
        the key) or CERT_NO_RESTART when the last answer does not ask for a restart;
        firmware without the methods CERT_NOT_SUPPORTED. Every error leaves here without the
        frames of the upload (_detached), so no reference to the key outlives this call.

        When the device took the certificate but not its key (refused, no restart_required,
        no answer), it would keep a certificate without a matching key and skip its HTTPS
        listener at its next own restart (a device with Enhanced Security could then be
        reachable neither over HTTPS nor over HTTP): the certificate is withdrawn again,
        best effort, without a restart (shelly.remove_server_certificate: the device drops
        certificate and key and is back to what it had before – its factory certificate or
        none – at its next restart); the outcome is logged, the job error stays the one of
        the upload."""
        failure: BaseException | None = None
        taken = accepted = False
        try:
            await shelly.put_server_certificate(self.session, origin, made.cert_pem, auth)
            taken = True
            accepted = await shelly.put_server_key(self.session, origin, made.key_pem, auth)
        except UnsupportedError:
            failure = ShellyError(CERT_NOT_SUPPORTED)
        except (DeviceError, RejectedError) as err:
            _detached(err)
            failure = ShellyError(CERT_REJECTED.format(error=_refusal_text(err)))
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            failure = _detached(err)
        finally:
            del made  # the key is not needed any more: this frame (part of an error raised below) drops it
        if failure is None and not accepted:
            failure = ShellyError(CERT_REJECTED.format(error=CERT_NO_RESTART))
        if failure is None:
            return
        if taken:
            await self._withdraw_certificate(dev, origin, auth)
        raise failure  # outside the except clauses: no context, no frames of the upload

    async def _withdraw_certificate(self, dev: Device, origin: str, auth: DeviceAuth | None) -> None:
        """Best effort after a certificate taken without its key (see _upload_certificate):
        Shelly.PutHTTPServerCert with "data": null, no restart; logged either way, an error
        is not raised."""
        name = dev.get("name")
        try:
            done = await shelly.remove_server_certificate(self.session, origin, auth)
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            log.warning("%s: the certificate without its key could not be withdrawn (%s) – the Shelly may skip "
                        "HTTPS at its next restart", name, error_text(err, 120) or type(err).__name__)  # fmt: skip
            return
        log.info("%s: the certificate taken without its key was withdrawn%s", name,
                 "" if done else " (restart_required: false)")  # fmt: skip

    async def _remove_certificate(self, device_id: str, dev: Device, job: dict[str, Any]) -> None:
        """Remove: identity and credentials (_cert_target), Shelly.PutHTTPServerCert with
        "data": null over the pinned https origin (the answer must ask for a restart, else
        ShellyError CERT_REMOVE_REJECTED; nothing changes then), Shelly.Reboot. From the
        restart command on the pin is gone (origin stays https, no pin; saved, registry
        rebuilt, logged). Then the wait for the device (_after_removal): a certificate at
        443 is kept as tls_seen (after "factory": the existing trust dialog), port 443
        refusing while the same device answers over plain HTTP switches the device straight
        back to http (after "http", _removed_to_http: the removal confirms it, as "Back to
        HTTP" does; no https_off left), neither within RESTART_WAIT_S raises
        CERT_REMOVE_TIMEOUT (after None). The removal is in the activity log either way.
        A restart command that is refused or never reaches the device raises
        CERT_REMOVE_NO_RESTART and keeps the pin (the device drops its certificate at its next
        restart; the next check shows what it presents then); the confirmed removal is
        recorded for that pin (CERT_REMOVAL_PENDING, saved, logged) so the restart of a later
        installation may switch the device back to http (_back_after_restart); an entry that was removed from
        the list or got another address meanwhile keeps its pin as well (CERT_SKIP_UNKNOWN /
        CERT_STATE_MOVED)."""
        origin = str(dev["origin"])
        auth = await self._cert_target(device_id, dev)
        job["step"] = CERT_STEP_SEND
        try:
            accepted = await shelly.remove_server_certificate(self.session, origin, auth)
        except UnsupportedError:
            raise ShellyError(CERT_NOT_SUPPORTED) from None
        except (DeviceError, RejectedError) as err:
            raise ShellyError(CERT_REMOVE_REJECTED.format(error=_refusal_text(err))) from None
        if not accepted:
            raise ShellyError(CERT_REMOVE_REJECTED.format(error=CERT_NO_RESTART))
        job["step"] = CERT_STEP_RESTART
        try:
            started = await self._cert_restart(dev, auth)
        except CERTIFICATE_ERRORS:
            raise
        except (TimeoutError, ShellyError, aiohttp.ClientError, OSError) as err:
            text = error_text(err, 200) or type(err).__name__
            self._record_removal(device_id, dev, origin)
            raise ShellyError(CERT_REMOVE_NO_RESTART.format(error=text)) from None
        if self.devices.get(device_id) is not dev:  # merged into another entry or removed from the list meanwhile
            raise ShellyError(CERT_SKIP_UNKNOWN)
        if dev.get("origin") != origin:  # the entry got another address meanwhile: its pin is not touched
            raise ShellyError(CERT_STATE_MOVED)
        name, user = dev.get("name"), job["user"]
        old = dev.pop("tls", None)
        dev.pop("tls_seen", None)
        dev.pop(CERT_REMOVAL_PENDING, None)
        self._rebuild_pins()
        self.save()
        short = short_fingerprint(old["sha256"]) if valid_pin(old) else None
        log.info("%s: HTTPS certificate removed by %s – pin %s dropped", name, user, short)
        after: str | None = None
        try:
            after = await self._after_removal(dev, started, old)
        finally:
            job["after"] = after
            if self.devices.get(device_id) is dev:
                self.save()
            self.events.add(
                "device", severity="success" if after else "warning", action="certificate_removed", device=name,
                fingerprint=short, after=after, user=user,
            )  # fmt: skip
        if after is None:
            raise ShellyError(CERT_REMOVE_TIMEOUT)
        if after == CERT_AFTER_HTTP and self.devices.get(device_id) is dev and dev.get("origin") == origin:
            self._removed_to_http(dev, user)
        job["ok"] = True

    def _record_removal(self, device_id: str, dev: Device, origin: str) -> None:
        """The removal of the pinned certificate was taken but the device did not restart:
        record it for the pin (CERT_REMOVAL_PENDING, saved, logged), unless the entry was
        removed from the list, got another address or has no valid pin meanwhile."""
        pin = dev.get("tls")
        if self.devices.get(device_id) is not dev or dev.get("origin") != origin or not valid_pin(pin):
            return
        dev[CERT_REMOVAL_PENDING] = {"at": int(time.time()), "sha256": pin["sha256"]}
        self.save()
        log.info("%s: removal of the certificate pending until the next restart", dev.get("name"))

    def _removed_to_http(self, dev: Device, user: str, reason: str = BACK_REASON_REMOVAL) -> None:
        """HTTPS is off and the same device answers over plain HTTP at its IP – after the
        removal and its restart (_after_removal, CERT_AFTER_HTTP; reason BACK_REASON_REMOVAL),
        or after the restart of an installation that follows a removal taken without a
        restart (_back_after_restart; reason BACK_REASON_INSTALL): straight back to http,
        exactly like "Back to HTTP" (the confirmed removal is the user's confirmation) – the
        origin becomes 'http://<ip>:80', the pin (tls), tls_seen, https_off, new_ip, https_on
        and a recorded removal are dropped, the pin registry is rebuilt, saved and logged
        with the reason (app log) and as back_to_http (activity log)."""
        ip = shelly_net.origin_ip(str(dev.get("origin") or "")) or ""
        host = f"[{ip}]" if ":" in ip else ip
        dev["origin"] = f"http://{host}:80"
        for key in ("tls", "tls_seen", "https_off", "new_ip", "https_on", CERT_REMOVAL_PENDING):
            dev.pop(key, None)
        self._rebuild_pins()
        self.save()
        name = dev.get("name")
        log.info("%s: back to HTTP (%s) by %s", name, reason, user)
        self.events.add("device", action="back_to_http", device=name, user=user)

    async def _after_removal(self, dev: Device, started: float, old: object = None) -> str | None:
        """What the device shows after the removal and its restart (started, monotonic):
        CERT_AFTER_FACTORY with the certificate it presents at 443 kept as tls_seen (any
        certificate read after the device was seen down or after RESTART_DOWN_S – before
        that it is the one from before the restart), CERT_AFTER_HTTP with https_off set
        until the caller switches the device to http (port 443 refused and the same device
        answering GET /shelly over plain HTTP at its IP, _http_same_device, CERT_HTTP_SEEN
        polls in a row), None if neither within
        RESTART_WAIT_S. old: the dropped pin. Its certificate is never taken when it was made
        by this app or by another issuer (pin_origin "app" / "other"): removed with its key,
        it cannot come back, so a device that presents it has not restarted yet (a single
        missed read does not prove the restart). A factory certificate (or a pin without a
        stored issuer) may legitimately be presented again after the removal."""
        ip = shelly_net.origin_ip(str(dev.get("origin") or "")) or ""
        gone = (
            bytes.fromhex(old["sha256"])
            if valid_pin(old) and pin_origin(old) in (PIN_ORIGIN_APP, PIN_ORIGIN_OTHER)
            else None
        )  # the removed certificate that cannot come back
        went_down, http_seen = False, 0
        await asyncio.sleep(RESTART_SETTLE_S)
        while True:
            info, refused = await self._read_presented(ip)
            passed = time.monotonic() - started
            if info is not None and info.sha256 != gone and (went_down or passed >= RESTART_DOWN_S):
                dev["tls_seen"] = seen_entry(info)
                dev.pop("https_off", None)
                return CERT_AFTER_FACTORY
            went_down = went_down or info is None
            http_seen = http_seen + 1 if refused and await self._http_same_device(dev) else 0
            if http_seen >= CERT_HTTP_SEEN:
                log.info("%s: HTTPS switched off after the removal of the certificate", dev.get("name"))
                dev["https_off"] = {"at": int(time.time())}
                return CERT_AFTER_HTTP
            if passed >= RESTART_WAIT_S:
                return None
            await asyncio.sleep(RESTART_POLL_S if went_down else RESTART_DOWN_POLL_S)

    async def _install(
        self, device_id: str, dev: Device, sha: str, restart_first: bool = False, user: str | None = None
    ) -> tuple[bool, str | None]:
        """Actual installation: optional restart, pre-check, update command, wait for
        the target version. Returns (confirmed, diagnosis or None). user: the approver
        (a device whose HTTPS went off with a restart is switched back to http in their
        name, see _back_after_restart).

        The pre-check (_verify_unchanged: same MAC, still the checked build) runs before
        a restart and again before the update command – also before the command that
        follows a restart within _command_update – so a device swapped at the address or
        updated meanwhile is never sent the approved file. A sign-in refused after a
        restart stops the installation before the command (_read_link). Gen2+ sends the
        command over the RPC WebSocket (OTA events), HTTP only if nothing was sent
        there; Gen1 over HTTP. A certificate error (CERTIFICATE_ERRORS) before the update
        command stops the installation at once (nothing was sent, no retry); after the
        command it ends unconfirmed with the certificate text."""
        # 1. The approval is valid only for exactly this file and this device state
        if await asyncio.to_thread(shelly_cloud.file_sha256, data_paths.FW_DIR, dev["file"]) != sha:
            raise ShellyError("Firmware file was modified")
        auth = self._auth(device_id, dev)
        if restart_first:
            # Only the approved device is restarted: identity and build first
            await self._verify_unchanged(device_id, dev)
            await self._restart_and_wait(device_id, dev, auth, user)

        # 2. Pre-check again and trigger the update; the Shelly downloads from the app's
        # download server. Gen2+: over the device WebSocket, so the device's own OTA
        # events (progress, error) arrive; plain HTTP as fallback if the WebSocket is
        # unusable. Both tolerate a weak Wi-Fi (see _command_update).
        url = f"{self.download_base}/{dev['file']}"
        self._reset_download(device_id, dev)
        ota: dict[str, Any] = {
            "device_id": device_id,
            "dev": dev,
            "error": None,
            "failed": asyncio.Event(),  # ota_error
            "applied": asyncio.Event(),  # ota_success or 100 %
            "closed": asyncio.Event(),  # the device WebSocket ended (restart)
            "last": None,  # time of the last OTA event
            "events": False,  # True while the OTA events are followed
            "user": user,  # the approver (restarts before the update command, see _back_after_restart)
        }
        reader = await self._command_update(device_id, dev, url, auth, ota)
        ota["events"] = reader is not None
        self._set_step(
            device_id, "install", usual=None if reader is not None else STEP_USUAL_POLLING_S,
            give_up=INSTALL_NO_DOWNLOAD_S if reader is not None else INSTALL_WAIT_S,
        )  # fmt: skip
        dev.update(status=STATUS_INSTALLING, message="Update accepted, waiting for restart")
        self.save()
        try:
            return await self._await_target_version(device_id, dev, ota)
        except CERTIFICATE_ERRORS as err:
            # After the command the device answers with a certificate that needs a review:
            # the update may have run, the result stays unconfirmed (never "no answer")
            await self._note_certificate(dev, err)
            return self._unconfirmed(dev, error_text(err, 500))
        finally:
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            dev.pop("ota_progress", None)
            dev.pop("ota_phase", None)

    async def _await_target_version(self, device_id: str, dev: Device, ota: dict[str, Any]) -> tuple[bool, str | None]:
        """3. Wait for the result. Success only when the device reports exactly the
        target version (parsed version number; Gen1 the vX.Y.Z part). Gen2+ with
        OTA events: see _await_over_events; if the WebSocket ends before the update
        was applied, the version is polled (_await_by_polling). Another Shelly that
        answers a version query at the address (OtherDeviceError, refused at its /shelly
        answer) ends the wait at once: the result is unconfirmed with ANOTHER_SHELLY as the
        diagnosis (as in _confirm) and nothing more is sent to it.
        Returns (confirmed, diagnosis or None); raises ShellyError on an error."""
        try:
            if ota["events"]:
                result = await self._await_over_events(device_id, dev, ota)
                if result is not None:
                    return result
                log.info("%s: device WebSocket ended before the update was applied – polling the version", dev["name"])
                self._set_step(device_id, "install", usual=STEP_USUAL_POLLING_S, give_up=INSTALL_WAIT_S)
            return await self._await_by_polling(device_id, dev, ota)
        except OtherDeviceError:
            return self._unconfirmed(dev, ANOTHER_SHELLY)

    async def _await_over_events(
        self, device_id: str, dev: Device, ota: dict[str, Any]
    ) -> tuple[bool, str | None] | None:
        """Gen2+ with OTA events:
        - ota_error → error at once;
        - no download request after 2 min, or no new progress for 60 s (120 s with a weak
          Wi-Fi signal, _stall_limit) → error;
        - after 100 % / ota_success the Shelly must restart within 30 s (WebSocket
          closed or no answer), shown as "Restarting";
        - within 90 s after the restart it must report the target version; another
          version or no answer → error. The old version is an error too, unless a
          two-step update is expected (_two_step_expected): then the app waits for the
          second pass of the device (_await_second_pass).
        Returns None if the WebSocket ended before the update was applied (the
        caller polls instead)."""
        started = time.monotonic()
        while not ota["applied"].is_set():
            await self._wait_ota(ota, OTA_TICK_S, "applied", "closed")
            if ota["applied"].is_set():
                break
            if ota["closed"].is_set():
                return None
            now = time.monotonic()
            if ota["last"] is None and not self._downloaded(dev):
                if now - started >= INSTALL_NO_DOWNLOAD_S:
                    raise ShellyError(f"Target version not confirmed. {self._install_diagnosis(dev)}")
                continue
            stall = self._stall_limit(device_id)
            self._update_step(device_id, give_up=stall)  # downloading: the stall limit applies
            if now - (ota["last"] or started) >= stall:
                at = dev.get("ota_progress")
                raise ShellyError(
                    f"The update stopped{f' at {at} %' if at is not None else ''}: no progress "
                    f"from the Shelly for {stall} s"
                )

        # Applied: the Shelly restarts (its WebSocket closes or it stops answering)
        target = shelly.parse_version(dev["pending_version"])
        self._set_step(device_id, "reboot", give_up=OTA_RESTART_WAIT_S)
        applied_at = time.monotonic()
        restarted = ota["closed"].is_set()
        while not restarted and time.monotonic() - applied_at < OTA_RESTART_WAIT_S:
            info = await self._poll_version(device_id, dev)
            if info is None:
                restarted = True
            elif shelly.parse_version(info["version"]) == target:
                return await self._confirm(device_id, dev, info)  # restarted between two queries
            else:
                await self._wait_ota(ota, OTA_POLL_S, "closed")
                restarted = ota["closed"].is_set()
        if not restarted:
            raise ShellyError(
                f"The Shelly applied the update but did not restart within {OTA_RESTART_WAIT_S} s"
            )

        dev.update(ota_phase="restarting", message="The Shelly restarts")
        self._set_step(device_id, "verify", give_up=OTA_BOOT_WAIT_S)
        old = shelly.parse_version(dev["version"]) if dev.get("version") else None
        restart_at = time.monotonic()
        while time.monotonic() - restart_at < OTA_BOOT_WAIT_S:
            await self._wait_ota(ota, OTA_POLL_S)  # an ota_error over a still open WebSocket ends it at once
            info = await self._poll_version(device_id, dev)
            if info is None:
                continue
            reported = shelly.parse_version(info["version"])
            if reported == target:
                return await self._confirm(device_id, dev, info)
            if reported == old:
                if await self._two_step_expected(device_id, dev, info["version"]):
                    return await self._await_second_pass(device_id, dev, ota, info["version"])
                raise ShellyError(
                    f"After the restart the Shelly still reports {info['version']} – the update was not applied"
                )
            raise ShellyError(
                f"After the restart the Shelly reports {info['version']} instead of {dev['pending_version']}"
            )
        raise ShellyError(f"No answer from the Shelly within {OTA_BOOT_WAIT_S} s after the restart")

    @staticmethod
    def _two_step_possible(dev: Device) -> bool:
        """A two-step update can only happen on a Gen2+ device and never on a downgrade."""
        return dev.get("gen", 1) >= 2 and not dev.get("downgrade")

    async def _two_step_expected(self, device_id: str, dev: Device, reported: str) -> bool:
        """A Gen2+ update that came back on its old version (reported) may run in two
        steps: True if one of these signals says so –
        - the offer of the update server named several steps (step_target "", stored
          by the check; works without a device request),
        - the device lists the target version with nsteps in its available updates
          (shelly.update_nsteps; empty while the device has had no contact with the
          Shelly cloud for a day),
        - the update crosses TWO_STEP_VERSION: the old version (major, minor, patch)
          is below it, the target at or above it (pre-releases count as their number).
        Never for Gen1 or a downgrade (_two_step_possible). All signals are logged, for
        the diagnosis. The device steps are not read once a sign-in was refused in this
        installation, and a refused or blocked sign-in there is no signal either
        (_refused_after_command)."""
        if not self._two_step_possible(dev):
            return False
        target = str(dev["pending_version"])
        offer = dev.get("step_target") == ""
        nsteps = None
        if not self._signin_refused(device_id):
            try:
                nsteps = await shelly.update_nsteps(self.session, dev["origin"], target, self._auth(device_id, dev))
            except AuthError as err:
                self._refused_after_command(device_id, dev, "update steps", err)
        try:
            crossing = shelly.parse_version(reported)[:3] < TWO_STEP_VERSION <= shelly.parse_version(target)[:3]
        except ShellyError:
            crossing = False
        expected = offer or nsteps is not None or crossing
        log.info(
            "%s: back on %s after the update to %s – two-step update %s (offer with several steps: %s, "
            "steps reported by the device: %s, crossing %s: %s)",
            dev.get("name"), shelly.plain(reported, 64), shelly.plain(target, 64),
            "expected" if expected else "not expected", offer, nsteps, ".".join(map(str, TWO_STEP_VERSION)), crossing,
        )  # fmt: skip
        return expected

    async def _restarted(self, device_id: str, dev: Device, last_alive: float) -> bool:
        """The device answers again after a gap without answers (last_alive: time of its
        answer before the gap): True if it restarted in the gap – it runs shorter than the
        time since last_alive, the rule of the pre-check (_after_answer). False after a
        lost connection, and when the running time cannot be read – also after a refused
        or blocked sign-in, which ends the signed requests of this installation
        (_read_link after the command). At most one signed request."""
        uptime = (await self._read_link(device_id, dev, sent=True)).get("uptime")
        restarted = uptime is not None and uptime < time.monotonic() - last_alive
        log.info("%s: answers again after %d s without an answer (running for %s s) – %s", dev["name"],
                 round(time.monotonic() - last_alive), uptime, "restarted" if restarted else "connection lost")
        return restarted

    async def _await_second_pass(
        self, device_id: str, dev: Device, ota: dict[str, Any], version: str, polling: bool = False
    ) -> tuple[bool, str | None]:
        """Two-step update: the device came back on its old version (version) after an
        applied update and installs it a second time by itself – the app never sends a
        second command. The status stays installing, so the download server still
        serves the file to the device; the step is "install" with second_pass, "reboot"
        while the device does not answer, "install" again when it answers on the old
        version after that.

        Two phases:
        - the second pass must start within TWO_STEP_START_S: the device downloads the
          file again, or it stops answering (it restarts). Every poll compares the
          downloads of the device with the start (_own_downloads): a new GET from the
          device's own address counts, and one from an address of no known device (NAT)
          only if no other device was installing the same file when the GET arrived
          (record_download) – else it may be that device's and the start window stays
          as it is;
        - once the device downloaded the file again, the whole second pass (download,
          writing, restart) must end within TWO_STEP_FINISH_S – the download server
          reports no progress; after going down the device must answer within
          OTA_BOOT_WAIT_S.
        Exactly the target version: confirmed. Another version: error. The old version
        after a gap without answers that followed a new download (also one first seen
        after the gap): the running time decides (_restarted) – a restart means the update
        was not applied (error), a lost connection goes on waiting for the second pass.
        The old version after a gap without a new download goes on waiting within the
        first window. Returns (True, None); raises ShellyError otherwise.

        An ota_error of the device (ota: the OTA events of the installation, its WebSocket
        may still be open) ends the wait at once with that error (raises OtaError), also
        with polling.

        polling: the installation runs without the device connection (_await_by_polling,
        same rules and limits): instead of an error the result is "unconfirmed" with the
        diagnosis of that path, (False, diagnosis)."""
        target = shelly.parse_version(dev["pending_version"])
        old = shelly.parse_version(version)

        def failed(error: ShellyError, unexpected: str | None = None) -> tuple[bool, str | None]:
            """The second pass ended without the target version (unexpected: the other
            version the device reports): the error is raised, or with polling the result
            is unconfirmed (the hint of the other version, else the two-step diagnosis)."""
            if not polling:
                raise error
            log.info("%s: second pass without the device connection ended: %s", dev["name"], error)
            return self._unconfirmed(dev, (
                f"The Shelly reports {unexpected} instead of the target version {dev['pending_version']}"
                if unexpected else self._install_diagnosis(dev, two_step=True)
            ))  # fmt: skip

        dev.pop("ota_progress", None)  # the progress of the first pass is over
        dev.pop("ota_phase", None)
        started = time.monotonic()
        downloads = self._own_downloads(device_id, dev)  # downloads so far that can only be this device's
        served_at: float | None = None  # time the device downloaded the file again
        down_since: float | None = None  # time the device stopped answering
        last_alive = started  # last answer of the device (it just answered on its old version)
        self._set_step(device_id, "install", usual=TWO_STEP_USUAL_S, give_up=TWO_STEP_START_S)
        self._update_step(device_id, second_pass=True)
        log.info("%s: waiting up to %d s for the second pass of the update", dev["name"], TWO_STEP_START_S)
        while True:
            await self._wait_ota(ota, OTA_POLL_S)
            info = await self._poll_version(device_id, dev)
            now = time.monotonic()
            if served_at is None and self._own_downloads(device_id, dev) > downloads:
                served_at = now
                log.info("%s: second pass – the Shelly downloads the file again from the app", dev["name"])
                if info is not None and down_since is None:  # answering: the step shows the new limit
                    self._update_step(device_id, quiet=now, usual=STEP_USUAL_POLLING_S, give_up=TWO_STEP_FINISH_S)
            if info is None:
                if down_since is None:  # the device restarts (or the connection is lost)
                    down_since = now
                    log.info("%s: second pass – no answer from the Shelly (%s)", dev["name"],
                             "after downloading the file again" if served_at is not None else "no new download seen")
                    self._set_step(device_id, "reboot", usual=OTA_RESTART_WAIT_S, give_up=OTA_BOOT_WAIT_S)
                elif now - down_since >= OTA_BOOT_WAIT_S:
                    error = ShellyError(f"No answer from the Shelly within {OTA_BOOT_WAIT_S} s after the restart")
                    return failed(error)
                continue
            reported = shelly.parse_version(info["version"])
            if reported == target:
                log.info("%s: installed in two steps", dev["name"])
                return await self._confirm(device_id, dev, info)
            if reported != old:
                return failed(ShellyError(
                    f"After the restart the Shelly reports {info['version']} instead of {dev['pending_version']}"
                ), unexpected=info["version"])  # fmt: skip
            if down_since is not None:  # answers again on the old version
                down_since = None
                if served_at is None:  # no new download seen (also none in the gap): the first window goes on
                    self._set_step(device_id, "install", usual=TWO_STEP_USUAL_S, give_up=TWO_STEP_START_S)
                    self._update_step(device_id, since=started, quiet=started)
                elif await self._restarted(device_id, dev, last_alive):
                    return failed(ShellyError(
                        f"After the restart the Shelly still reports {info['version']} – the update was not applied"
                    ))  # fmt: skip
                else:  # connection lost during the new download: the second pass goes on
                    self._set_step(device_id, "install", usual=STEP_USUAL_POLLING_S, give_up=TWO_STEP_FINISH_S)
                    self._update_step(device_id, since=served_at, quiet=served_at)
            last_alive = time.monotonic()
            if served_at is not None:
                if now - served_at >= TWO_STEP_FINISH_S:
                    return failed(ShellyError(
                        f"After the restart the Shelly still reports {info['version']}. The update to "
                        f"{dev['pending_version']} can run in two steps, but the second step did not finish within "
                        f"{TWO_STEP_FINISH_S} s – start the update again"
                    ))  # fmt: skip
            elif now - started >= TWO_STEP_START_S:
                return failed(ShellyError(
                    f"After the restart the Shelly still reports {info['version']}. The update to "
                    f"{dev['pending_version']} can run in two steps, but the second step did not start within "
                    f"{TWO_STEP_START_S} s – start the update again"
                ))  # fmt: skip

    async def _poll_version(self, device_id: str, dev: Device) -> dict[str, Any] | None:
        """Device info, or None while the Shelly does not answer (restart). A refused or
        blocked sign-in of the query (it signs only if /shelly lacks a field) also gives
        None and ends the signed requests of this installation (_version_refused). A
        certificate error (CERTIFICATE_ERRORS) is raised: the device answered, with
        another certificate (see _install); so is OtherDeviceError: another Shelly answers
        at the address, refused at its /shelly answer (see _device_info and
        _await_target_version)."""
        try:
            return await self._device_info(dev, self._poll_auth(device_id))
        except (OtherDeviceError, *CERTIFICATE_ERRORS):
            raise
        except AuthError as err:
            self._version_refused(device_id, dev, err)
            return None
        except (TimeoutError, aiohttp.ClientError, ShellyError) as err:
            log.debug("Waiting for %s: %s", dev["name"], err)
            return None

    def _version_refused(self, device_id: str, dev: Device, err: AuthError) -> None:
        """A version query after the update command met a refused or blocked sign-in: the
        later queries go out without credentials (_poll_auth). Recorded once – after the
        first refusal the queries are unsigned, and their refusal is no further attempt."""
        if not self._signin_refused(device_id):
            self._refused_after_command(device_id, dev, "version", err)

    async def _wait_ota(self, ota: dict[str, Any], seconds: float, *events: str) -> None:
        """Sleep up to seconds or until one of the named OTA events is set; an
        ota_error raises OtaError at once."""
        waiters = [asyncio.ensure_future(ota[name].wait()) for name in ("failed", *events)]
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        if ota["failed"].is_set():
            raise shelly.OtaError(self._ota_error_text(ota["dev"], ota["error"]))

    async def _confirm(self, device_id: str, dev: Device, info: dict[str, Any]) -> tuple[bool, str | None]:
        """The device reports the target version: installed, (True, None) – only if it is the
        device of the installation (its MAC address and generation, see answers_other);
        another Shelly at the address leaves the result unconfirmed (ANOTHER_SHELLY as the
        diagnosis) and the entry as it is. The time of the installation is kept as
        installed_at (seconds; last_update also changes when an update made elsewhere is
        found). The device answered: the markers of an earlier error (unreachable,
        device_failed) are dropped."""
        if answers_other(dev, info.get("gen"), info.get("mac")):
            return self._unconfirmed(dev, ANOTHER_SHELLY)
        now = int(time.time())
        dev.update(
            info,
            status=STATUS_CURRENT,
            file=None,
            sha256=None,
            last_update=now,
            installed_at=now,
            message="Updated",
        )
        dev.pop("unreachable", None)
        dev.pop("device_failed", None)
        dev.pop("tls_seen", None)  # the pinned certificate (if any) was accepted
        title = "Shelly downgraded" if dev.get("downgrade") else "Shelly updated"
        if device_id not in self.notify_muted:
            await self.notify(f"{title}: {dev['name']}", markdown_text(info["version"]), f"sfm_{device_id}")
        return True, None

    @staticmethod
    def _unconfirmed(dev: Device, diagnosis: str) -> tuple[bool, str | None]:
        """End of a wait without the device connection that did not see the target
        version: the result is unconfirmed, with the diagnosis."""
        log.warning("Installation %s not confirmed: %s", dev["name"], diagnosis)
        dev.update(status=STATUS_UNCLEAR, message=f"Target version not confirmed. {diagnosis}")
        return False, diagnosis

    async def _await_by_polling(self, device_id: str, dev: Device, ota: dict[str, Any]) -> tuple[bool, str | None]:
        """Without OTA events: wait 30 s, then check every 10 s until the Shelly is
        reachable again, at most 5 min. A different version (also a newer one) is
        never reported as success. If it has not even requested the file after
        2 min, stop waiting – the update will never arrive. A Gen2+ ota_error event
        still ends the wait at once (raises OtaError).

        Two-step update: a Gen2+ device that downloaded the file, stopped answering and
        answers again on its old version is checked for a restart by its running time
        (_restarted: a lost connection, or an unknown running time, is no restart and
        waits for the next gap). After a restart the device is asked once whether a second
        pass is expected (_two_step_expected). If so, the second pass is awaited with the
        rules, limits and steps of the events path (_await_second_pass with polling);
        without the target version the result stays unconfirmed, with the two-step
        diagnosis."""
        target = shelly.parse_version(dev["pending_version"])
        old = shelly.parse_version(dev["version"]) if dev.get("version") else None
        unexpected = None  # last reported version that is neither old nor target
        checked = False  # the restart after the download was checked (no second check)
        went_down = False  # the device stopped answering after the download (maybe its restart)
        gap_from = 0.0  # time of the last answer before that gap (the restart check measures from it)
        started = time.monotonic()
        last_alive = started  # last answer of the device (before the first one: the update command)
        await self._pause(ota, INSTALL_FIRST_CHECK_S, dev)
        while (elapsed := time.monotonic() - started) < INSTALL_WAIT_S:
            downloaded = self._downloaded(dev)
            check_restart = False  # back on the old version after a gap: did it restart?
            try:
                info = await self._device_info(dev, self._poll_auth(device_id))
                reported = shelly.parse_version(info["version"])
                last_alive = time.monotonic()  # a valid answer: the device runs
                if reported == target:
                    return await self._confirm(device_id, dev, info)
                # Neither old nor target: keep waiting (polling is unchanged), but the
                # result can only be "unconfirmed" with this version as hint
                unexpected = info["version"] if reported != old else None
                if not unexpected and not downloaded and elapsed >= INSTALL_NO_DOWNLOAD_S:
                    break  # reachable, old version, nothing downloaded
                check_restart = not unexpected and went_down and not checked
            except (OtherDeviceError, *CERTIFICATE_ERRORS):
                raise  # another Shelly (see _await_target_version), or another certificate (see _install)
            except (TimeoutError, aiohttp.ClientError, ShellyError) as err:
                if isinstance(err, AuthError):
                    self._version_refused(device_id, dev, err)  # no further signed query (counted as no answer)
                log.debug("Waiting for %s: %s", dev["name"], err)  # restart – expected
                if downloaded and not went_down:
                    went_down, gap_from = True, last_alive
            if check_restart:
                if not self._two_step_possible(dev):
                    checked = True  # Gen1 or a downgrade: no running time needed
                elif await self._restarted(device_id, dev, gap_from):
                    checked = True
                    if await self._two_step_expected(device_id, dev, info["version"]):
                        return await self._await_second_pass(device_id, dev, ota, info["version"], polling=True)
                else:
                    went_down = False  # a lost connection, not the restart: wait for the next gap
            if dev.get("ota_progress") is None:  # the device's own progress is more precise
                dev["message"] = (
                    "Firmware transferred, waiting for restart"
                    if downloaded
                    else "Waiting for the Shelly to download the firmware"
                )
            await self._pause(ota, INSTALL_POLL_S, dev)

        return self._unconfirmed(dev, (
            f"The Shelly reports {unexpected} instead of the target version {dev['pending_version']}"
            if unexpected else self._install_diagnosis(dev)
        ))  # fmt: skip

    async def _update_over_websocket(
        self, dev: Device, url: str, auth: DeviceAuth | None, ota: dict[str, Any]
    ) -> asyncio.Task[None] | None:
        """Gen2+: open the device WebSocket and send Shelly.Update over it.

        Returns the task that reads the device's OTA events, or None if the
        WebSocket is not usable before anything was sent (the caller then sends the
        command over HTTP) – not after a certificate error (CERTIFICATE_ERRORS), which
        is raised: the HTTP request needs the same certificate. A refusal by the device
        raises as with HTTP. If the
        command was sent but its answer is lost, the update may run: it is never
        sent a second time, the events and the version polling continue."""
        headers = getattr(self.session, "headers", None)
        try:
            channel = shelly.OtaChannel(dev["origin"], auth, headers)
            await channel.__aenter__()
        except CERTIFICATE_ERRORS:
            raise  # nothing was sent; HTTP needs the same certificate: the installation stops
        except (TimeoutError, aiohttp.ClientError, OSError, ShellyError) as err:
            log.info("%s: device WebSocket not available (%s) – update command via HTTP",
                     dev["name"], error_text(err, 120) or type(err).__name__)
            return None
        try:
            accepted = await channel.update(url)
        except shelly.ChannelUnavailable as err:
            await channel.__aexit__(None, None, None)
            log.info("%s: device WebSocket closed (%s) – update command via HTTP", dev["name"], err)
            return None
        except BaseException:
            await channel.__aexit__(None, None, None)
            raise
        if accepted is None:
            log.warning("%s: no answer to the update command – waiting for the device", dev["name"])
        return asyncio.create_task(self._read_ota_events(dev, channel, ota))

    async def _read_ota_events(self, dev: Device, channel: shelly.OtaChannel, ota: dict[str, Any]) -> None:
        """Follow the OTA events of one installation until the device restarts:
        progress and state go to the device row, ota_error ends the installation."""
        try:
            async for event in channel.events():
                kind, msg = event["event"], event["msg"]
                ota["last"] = time.monotonic()
                self._update_step(ota["device_id"], quiet=ota["last"])  # progress: no longer quiet
                if kind == "ota_progress" and event["progress"] is not None:
                    dev["ota_progress"] = event["progress"]
                    dev["message"] = f"The Shelly is downloading the firmware: {event['progress']} %"
                    if event["progress"] >= 100:
                        ota["applied"].set()
                elif kind == "ota_begin":
                    dev["ota_progress"] = dev.get("ota_progress") or 0
                    dev["message"] = "The Shelly started the update"
                elif kind == "ota_success":
                    dev["ota_progress"] = 100
                    dev["message"] = "Update applied, the Shelly restarts"
                    ota["applied"].set()
                elif kind == "ota_error":
                    ota["error"] = msg or "no details"
                    ota["failed"].set()
                    return
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.debug("%s: device WebSocket ended: %s", dev["name"], err)  # restart – expected
        finally:
            ota["closed"].set()
            await channel.__aexit__(None, None, None)

    async def _pause(self, ota: dict[str, Any], seconds: float, dev: Device) -> None:
        """Sleep while waiting for the device; ends at once on a Gen2+ ota_error."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ota["failed"].wait(), seconds)
        if ota["failed"].is_set():
            raise shelly.OtaError(self._ota_error_text(dev, ota["error"]))

    def _ota_error_text(self, dev: Device, error: str) -> str:
        """Message of a Gen2+ ota_error. If the download server has served the file to
        this device, the device got it and rejected it (e.g. an installed version too
        old for a direct update); otherwise the download most likely did not reach it: a
        Shelly reports a failed connection with such an error. Then the rejected addresses
        are named (_rejected_text), else the address to check with the port of the host
        (host_port; "from the Network section" while it is not known or switched off)."""
        if self._downloaded(dev):
            return (
                f"The Shelly reports an update error: {error}. It downloaded the firmware but "
                "rejected it – the installed version may be too old for a direct update to "
                f"{dev.get('pending_version')}: install an intermediate version first (web "
                "interface of the Shelly or upload in the Firmware tab)"
            )
        rejected = self._rejected_text(dev)
        if rejected:
            return (
                f"The Shelly reports an update error: {error}. A Shelly also reports a failed connection "
                f"to the download server like this. {rejected}."
            )
        port = self.host_port if self.host_port_known else None
        if port is None:
            return (
                f"The Shelly reports an update error: {error}. A Shelly also reports a failed connection "
                f"to the download server like this. Check that {self.download_base} is reachable from the "
                "Shelly (IP of Home Assistant, port from the Network section)."
            )
        return (
            f"The Shelly reports an update error: {error}. A Shelly also reports a failed connection "
            f"to the download server like this. Check that {self.download_base} is reachable from the "
            f"Shelly (LAN IP address of Home Assistant, port {port})."
        )

    # ----------------------------------------------------------------------------- Download server support

    def may_download(self, name: str, client_ip: str) -> bool:
        """May client_ip download the file name? Only the file of a running installation
        (the device is in installing: from its start to its result, also while a two-step
        update waits for its second pass), optionally only to the installing Shellys. A
        provided update that is not being installed is never served. Rejected attempts on
        such files are recorded for the installation diagnosis; served downloads are counted
        by record_download (GET only). The connection test has its own address (test_fetched)."""
        owners = [d for i, d in self.devices.items() if i in self.installing and d.get("file") == name]
        if not owners:
            return False  # unknown file: record nothing
        allowed = not self.restrict_downloads or any(
            shelly_net.origin_ip(d.get("origin", "")) == client_ip for d in owners
        )
        record = self.downloads.setdefault(name, {"served": {}, "rejected": set()})
        if not allowed and len(record["rejected"]) < 8:  # limited in case someone floods requests
            record["rejected"].add(client_ip)
        return allowed

    def record_download(self, name: str, client_ip: str) -> None:
        """Count a GET that starts the transfer of a provided file, per client
        address (parallel installations of one firmware share the file). At most
        MAX_SERVED_IPS addresses are recorded per file, but the address of a device that
        installs this file is always counted: its own downloads decide its installation
        (also the start of the second pass of a two-step update). A GET from an address of
        no known device is also attributed to the installation at that moment, if it is
        the only one of this file (see _own_downloads)."""
        record = self.downloads.get(name)
        if record is None:
            return
        served = record["served"]
        if client_ip in served or len(served) < MAX_SERVED_IPS or any(
            d.get("status") == STATUS_INSTALLING and d.get("file") == name
            and shelly_net.origin_ip(d.get("origin", "")) == client_ip
            for d in self.devices.values()
        ):  # fmt: skip
            served[client_ip] = served.get(client_ip, 0) + 1
        if client_ip not in self._known_addresses():
            # An address of no known device (NAT, see _served_counts): attributed only if
            # exactly one installation holds this file now – judged when the GET arrives,
            # so a device that is still sending its command (status not yet installing) or
            # that has ended its installation meanwhile is never mistaken for another one
            holders = [d for d in self.installing if (self.devices.get(d) or {}).get("file") == name]
            if len(holders) == 1:
                attributed = record.setdefault("attributed", {})
                attributed[holders[0]] = attributed.get(holders[0], 0) + 1

    def download_owner(self, name: str, client_ip: str) -> str | None:
        """The device whose running installation fetches the file name from client_ip (its
        own address), else None – taken when a GET arrives, before the transfer (see
        record_served)."""
        for device_id in self.installing:
            dev = self.devices.get(device_id) or {}
            if dev.get("file") == name and shelly_net.origin_ip(str(dev.get("origin") or "")) == client_ip:
                return device_id
        return None

    def record_served(self, device_id: str, name: str) -> None:
        """A complete download of the file name by the device device_id during its
        installation (download_owner; the download server calls it only after the whole
        file was sent): counts as a passed test of the download server. Stored on the
        device (served_ok {"at", "url", "port"}) and as the newest one of all devices
        (last_download {"at", "url", "port", "device"}), both with the download base URL
        and the host port in use (None while the port is not known); shown only while both
        stay the current ones (current_download)."""
        dev = self.devices.get(device_id)
        if dev is None or dev.get("file") != name or not self.download_base:
            return
        port = self.host_port if self.host_port_known else None
        record: dict[str, Any] = {"at": int(time.time()), "url": self.download_base, "port": port}
        dev["served_ok"] = record
        self.last_download = {**record, "device": str(dev.get("name") or "?")}
        self.save()

    def _known_addresses(self) -> set[str | None]:
        """IP addresses of all known devices (None: an origin without a usable address)."""
        return {shelly_net.origin_ip(d["origin"]) for d in self.devices.values() if d.get("origin")}

    def _served_counts(self, dev: Device) -> tuple[int, int]:
        """GETs of this device's file so far: (from the device's own address, from
        addresses that belong to no known device). The latter cannot be attributed: with
        network address translation (Docker without the sender IP, a router between the
        networks; served only with restrict_downloads_to_devices off) every request comes
        from such an address. Requests from the address of another known device are
        that device's and never count."""
        served = (self.downloads.get(str(dev.get("file"))) or {}).get("served") or {}
        own = int(served.get(shelly_net.origin_ip(dev.get("origin", "")), 0))
        known = self._known_addresses()
        return own, sum(int(count) for address, count in served.items() if address not in known)

    def _own_downloads(self, device_id: str, dev: Device) -> int:
        """GETs of this device's file that can only be its own: from its own address, plus
        those from an address of no known device that arrived while this device was the
        only installation of the file (record_download; with NAT every download comes from
        such an address). Counts only grow; the second pass of a two-step update compares
        them with its start."""
        record = self.downloads.get(str(dev.get("file"))) or {}
        own = int((record.get("served") or {}).get(shelly_net.origin_ip(dev.get("origin", "")), 0))
        return own + int((record.get("attributed") or {}).get(device_id, 0))

    def _served_count(self, dev: Device) -> int:
        """GETs of this device's file served to it so far: its own address and every
        address that cannot be attributed (see _served_counts) – counted for every device
        of that file, for the download diagnosis."""
        return sum(self._served_counts(dev))

    def _reset_download(self, device_id: str, dev: Device) -> None:
        """Forget earlier downloads of this device only (installation start)."""
        record = self.downloads.get(str(dev.get("file")))
        if record is not None:
            record["served"].pop(shelly_net.origin_ip(dev.get("origin", "")), None)
            record.get("attributed", {}).pop(device_id, None)

    def _downloaded(self, dev: Device) -> bool:
        """True if this device has started downloading its file (see _served_count)."""
        return self._served_count(dev) > 0

    def _install_diagnosis(self, dev: Device, two_step: bool = False) -> str:
        """Explains why the target version was not reached. two_step: a second pass of
        a two-step update was expected but the target version did not come."""
        if two_step and self._downloaded(dev):
            # Unconfirmed cannot be installed directly: a check of the device provides it again
            return (
                f"The Shelly still reports {dev.get('version')}. The update to {dev.get('pending_version')} "
                "can run in two steps, but the second step did not finish – check the device, then install again"
            )
        if self._downloaded(dev):
            return (
                "The Shelly downloaded the firmware but still reports "
                f"{dev.get('version')} – check the device log or the Shelly's web interface "
                "and try again with enabled websocket debugging"
            )
        rejected = self._rejected_text(dev)
        if rejected:
            return rejected
        return self._never_requested_text()

    def _rejected_text(self, dev: Device) -> str | None:
        """The addresses the download server refused the file of the device (may_download) and
        what to do; None if there are none."""
        rejected = (self.downloads.get(str(dev.get("file"))) or {}).get("rejected")
        if not rejected:
            return None
        return (
            f"Download rejected: request came from {', '.join(sorted(rejected))}, not from the device IP "
            f"{shelly_net.origin_ip(dev['origin'])}. Disable the option restrict_downloads_to_devices"
        )

    def _never_requested_text(self) -> str:
        """Diagnosis of an installation whose file was never requested (see _install_diagnosis)."""
        return (
            f"The Shelly never requested the firmware – is {self.download_base} reachable "
            "from the Shelly (IP of Home Assistant, port from the Network section)?"
        )

    # ----------------------------------------------------------------------- Connection test of the server

    def test_devices(self) -> list[str]:
        """Devices that can run a connection test (Gen2+ with a checked address, not
        removed, ignored or busy), the ones that answered last first. A sleeping battery
        device is left out: it would not answer."""
        found = [
            (device_id, dev)
            for device_id, dev in self.devices.items()
            if (dev.get("gen") or 0) >= 2
            and dev.get("origin")
            and not dev.get("removed")
            and not dev.get("ignored")
            and dev.get("battery") is not True
            and dev.get("status") != STATUS_ASLEEP
            and device_id not in self.installing
            and device_id not in self.restoring
        ]
        found.sort(key=lambda item: (item[1].get("status") == STATUS_ERROR, -(item[1].get("last_success") or 0)))
        return [device_id for device_id, _dev in found]

    def test_fetched(self, token: str, client_ip: str, consume: bool) -> bool:
        """Download server: may client_ip fetch the test address with token? Only the
        device of the running test, and only once (consume: a GET; HEAD does not count).
        Requests with the right token from another address are recorded for the result."""
        test = self._test
        if test is None or not hmac.compare_digest(token, test["token"]):
            return False
        if client_ip != test["ip"]:
            if len(test["from"]) < TEST_FROM_MAX:
                test["from"].add(client_ip)
            return False
        if test["fetched"]:
            return False
        if consume:
            test["fetched"] = True
        return True

    async def run_connection_test(self, device_id: str | None, user: str = "unknown") -> dict[str, Any]:
        """Connection test of the download server: a Gen2+ Shelly fetches a test address
        of the download server (HTTP.GET), which answers only during this test, only to
        that device and only once, with a short text (never a file). Nothing is changed
        on the device. device_id None: the first device of test_devices that answers
        (at most TEST_TRIES are tried). The result is stored (connection_test), logged
        and returned; ShellyError if the test cannot start."""
        if self.download_base_issue:
            raise ShellyError(DOWNLOAD_BASE_MESSAGES[self.download_base_issue])
        if self._test is not None or self._test_lock.locked():
            raise ShellyError("A connection test is already running")
        candidates = self.test_devices()
        if device_id is not None:
            if device_id not in candidates:
                raise ShellyError("This device cannot run the test now (Gen 2 or newer, checked, not busy)")
            candidates = [device_id]
        if not candidates:
            raise ShellyError("No Shelly of Gen 2 or newer is known yet – run a check first")
        url = str(self.download_base)
        result: dict[str, Any] = {}
        async with self._test_lock:
            for tried in candidates[:TEST_TRIES]:
                result = await self._test_with(tried, url)
                if not result.pop("silent", False):
                    break  # the device answered: its result counts
        self._keep_test_result(result, url, user)
        return result

    def _keep_test_result(self, result: dict[str, Any], url: str, user: str) -> None:
        """Store the result of a connection test of url (connection_test) with its time and
        log it (user: who started the test or the installation it follows)."""
        result.update(at=int(time.time()), url=url)
        self.connection_test = result
        self.save()
        outcome = "reachable" if result["ok"] else result["error"]
        if result.get("detail"):
            outcome += f" ({result['detail']})"  # the device's raw answer
        log.info("Connection test with %s: %s", result.get("device"), outcome)
        self.events.add(
            "connection", ok=result["ok"], severity="success" if result["ok"] else "error", device=result.get("device"),
            url=url, error=result.get("error"), detail=result.get("detail"), user=user,
        )  # fmt: skip

    async def _test_after_failure(
        self, device_id: str, dev: Device, failure: BaseException | str, user: str
    ) -> str | None:
        """Connection test with the device of a failed installation, before its result is
        written: a sentence with the outcome for the message, None without a test or when the
        device did not answer it. Only for a Gen2+ device that did not start the download and
        whose installation ended with an ota_error (failure: shelly.OtaError) or with the
        diagnosis that it never requested the firmware; never after a refused sign-in (the
        test is a signed request). The rules of the test stay (test_fetched: this device,
        once, never a file); one test at a time (_test_lock: a test of the user and those of
        parallel installations come first). The result is kept and logged like a test of the
        user (user: the approver of the installation). An unexpected error of the test is only
        logged: the failure itself is always recorded."""
        never = str(failure).endswith(self._never_requested_text())
        if (
            not (never or isinstance(failure, shelly.OtaError))
            or (dev.get("gen") or 0) < 2
            or self._downloaded(dev)
            or self.download_base_issue
            or self._signin_refused(device_id)
        ):
            return None
        url = str(self.download_base)
        try:
            async with self._test_lock:
                if self.devices.get(device_id) is not dev:
                    return None
                result = await self._test_with(device_id, url)
        except Exception:
            log.exception("%s: unexpected error of the connection test", dev.get("name"))
            return None
        if result.pop("silent", False):
            return None  # nothing is known about the download server
        self._keep_test_result(result, url, user)
        if result["ok"]:
            return (
                f"Connection test with this Shelly passed ({result['seconds']} s) – the download server is "
                "reachable from it now"
            )
        return f"Connection test with this Shelly failed: {result['error']}"

    async def _test_with(self, device_id: str, url: str) -> dict[str, Any]:
        """One device of the connection test: {"ok", "device", "ip", "seconds", "error"};
        "silent" if the device itself did not answer (another one may be tried). Another
        Shelly at its address is refused before the signed request (_known_device): it counts
        as no answer of the device, with the error ANOTHER_SHELLY."""
        dev = self.devices[device_id]
        ip = shelly_net.origin_ip(str(dev["origin"])) or ""
        result: dict[str, Any] = {"ok": False, "device": dev.get("name"), "ip": ip, "seconds": None, "error": None}
        token = secrets.token_hex(16)
        self._test = {"token": token, "ip": ip, "fetched": False, "from": set()}
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await self._known_device(device_id, dev)
            started = loop.time()  # the time of the fetch alone
            origin, auth = str(dev["origin"]), self._auth(device_id, dev)
            answer = await shelly.fetch_test(self.session, origin, url + TEST_PATH + token, auth)
            seconds = round(loop.time() - started, 1)
            test = self._test
            if test["fetched"] and answer["code"] == 200:
                result.update(ok=True, seconds=seconds)
            elif test["from"]:
                others = ", ".join(sorted(test["from"]))
                result["error"] = (
                    f"The request reached the download server from {others}, not from the device address {ip} – "
                    "switch off the option “Serve downloads only to known Shellys” or check the network (NAT)"
                )
            elif answer["code"] is not None:
                result["error"] = (
                    f"Another web server answered at {url} (HTTP {answer['code']}) – check the IP address and the port"
                )
            else:
                result["error"] = "The device gave no answer code"
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            log.warning("Connection test: %s did not answer", dev.get("name"))
            result.update(error=f"Device not reachable: {error_text(err, 200) or type(err).__name__}", silent=True)
        except OtherDeviceError as err:
            log.warning("Connection test: %s – %s", dev.get("name"), err)
            result.update(error=str(err), silent=True)
        except ShellyError as err:
            raw = error_text(err, 300)
            result["error"] = shelly.fetch_error(raw, url)
            if result["error"] != raw:
                result["detail"] = raw  # the device's own answer: Logs tab, app log and bug ticket text only
        finally:
            self._test = None
        return result
