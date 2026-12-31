"""Manager, layer 8 of 9: the Schedules tab – schedules (restart, cloud and Bluetooth
on/off or a backup at a clock time) and scheduled installations ("Install at" of the installation
dialog).

Both are started by the loop run_timetable in main.py (start_due). Rules and the next
run of a schedule: timetable.py.

Scheduled installation: the approval of the installation dialog is stored on the
device ("planned") and carried out once at its time. It installs only the exact file
(SHA-256) that was approved, on a device that still runs the version shown in the
dialog, is neither ignored nor removed from Home Assistant, and – if the file is now
offered without the confirmation of the update server (store fallback) – only if the
plan was approved with the risk acknowledgment; otherwise the plan lapses (log warning,
Home Assistant notification). A device removed from Home Assistant cannot be scheduled
(plan_block). While a full check, a schedule run or work on the device itself goes on
(device_busy: an installation, a check, Reload Device Info, a restore, a restart from the
app), the plan waits up to RUN_WAIT_S (it stays "planned" meanwhile), then it lapses. The result of a scheduled
installation is sent as one Home Assistant notification (not also the usual "Shelly
updated").

Missed: a job is never made up for. Its time lies before the start of the app, or the
timetable started it more than LATE_SLACK_S after its time (timer slack only, e.g. a
blocked event loop or a suspended host): a schedule run is logged as missed, a
scheduled installation lapses (log warning and Home Assistant notification).

Schedule run: one action on the chosen devices; runs one at a time. While a check, an
installation, Reload Device Info or a store import runs, the run waits up to
RUN_WAIT_S, then it counts as missed; an automatic check due during a run waits for its
end the same way (then it is skipped). Left out (and named in the log): removed,
ignored and battery devices, devices that are installing, being checked or were
never checked, devices without the switch (Bluetooth: Gen1 too); a run of device
backups also a device installed less than 30 minutes ago (FRESH_INSTALL_S). One log entry per
run; its counts relate to all chosen devices, left-out ones included ("2 of 3
restarted · 1 left out"). A Home Assistant notification once per run if a device was
not reached or refused the action. A backup run stores only devices whose settings
changed since their newest backup and tries battery devices too – one that is asleep is
counted on its own, not failed ("3 stored · 17 unchanged · 1 asleep · 1 not backed up").
A missed run is only logged; a run cut off by the app stop is logged as interrupted.

Backup type "native" (device backups, see manager_backups): only while the keys of device
backups are stored – a run shows no key to anyone. Every device makes a device backup at
every run (it restarts once; nothing is skipped as unchanged), one that cannot gets an
app backup instead. Switching the key storage off pauses these schedules (switched off,
"paused": "keys" until saved again); so does the start of the app while it is off.

A device removed from the list ("Remove from list") is struck from the schedules that
name it (logged as a change; a schedule left without devices is switched off), a device
back in Home Assistant with a new ID is renamed in them.
"""

import asyncio
import logging
import time
from typing import Any

import aiohttp
import shelly_backup
import timetable
from events import worst
from manager_backups import APP_USER, BACKUP_PARALLEL, NO_KEYS_TEXT, RESULT_STORED
from manager_core import (
    BLOCK_BACKUP_RUN,
    BLOCK_CHECKING,
    BLOCK_FIRST_START,
    BLOCK_INSTALLING,
    BLOCK_RELOADING,
    BLOCK_REMOVED,
    BLOCK_RESTARTING,
    BLOCK_RESTORING,
    BLOCK_SCANNING,
    BLOCK_SCHEDULE,
    BLOCK_SETTING,
    BLOCK_STORE_IMPORT,
    BLOCKER_TEXTS,
    PENDING,
    STATUS_INSTALLING,
    STATUS_SKIPPED,
    Device,
    markdown_text,
    needs_review,
    other_shelly_found,
    unexpected_text,
)
from manager_installs import Installs
from shelly import AUTO, UNSUPPORTED, ShellyError, error_text, parse_version, plain, usable_time

log = logging.getLogger("sfm.manager")

# A job started later than this after its time counts as missed: no grace period, only
# the slack of the timer itself (jobs are set to whole minutes)
LATE_SLACK_S = 30
RUN_WAIT_S = 1800  # a schedule run or scheduled installation waits at most 30 min for running work
RUN_WAIT_POLL_S = 10  # and looks again every 10 s
# What a due scheduled installation waits for, per device_busy code (log entry and notification)
PLAN_WAIT_TEXTS = {
    BLOCK_INSTALLING: "the device was installing",
    BLOCK_CHECKING: "the device was being checked",
    BLOCK_RELOADING: "the device was being checked",
    BLOCK_RESTORING: "a backup was being restored to the device",
    BLOCK_RESTARTING: "the device was restarting",
    BLOCK_SETTING: "the settings of the device were being changed",
}
PLAN_WAIT_OTHER = "other work was running on the device"  # a device_busy code without a text of its own
NOTIFY_TITLE_PLAN = "Shelly firmware: scheduled installation"
# Why a scheduled installation does not start while a check found another Shelly at the device's
# address (other_shelly_found): a check keeps the plan then (the entry stays as it is), at its time it lapses
PLAN_OTHER_DEVICE = "another Shelly answers at the device's address"
# A schedule of device backups leaves out a device whose installation was confirmed less
# than this ago (assumption: Shelly names no time): a new firmware FINAL_ON_RESTART or later can
# fall back to the version before by itself, which the restart of a device backup ends
FRESH_INSTALL_S = 30 * 60
FINAL_ON_RESTART = (2, 2, 2)
FRESH_INSTALL_TEXT = "installed less than 30 minutes ago – a device backup would make the new firmware final"

SCHEDULE_USER = "Schedule"  # user of a run started by its time (log)


def _other_device(dev: Device) -> bool:
    """A check found another Shelly at the device's address (shelly.OtherDeviceError) and
    the device itself has not answered there since: a check or Reload Device Info that finds
    it again ends this (other_shelly_found)."""
    return other_shelly_found(dev)


def _clock(ts: float | int | None, tz: Any) -> str | None:
    """Local "YYYY-MM-DD HH:MM" of an epoch, None for none (or for a time no date can show,
    see usable_time)."""
    return timetable.local_text(ts, tz) if usable_time(ts) else None


class Schedules(Installs):
    """Scheduled installations and the schedules of the Schedules tab."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """See ManagerCore; adds the running jobs of the timetable (memory only)."""
        super().__init__(*args, **kwargs)
        self._timetable_tasks: set[asyncio.Task[Any]] = set()
        self._running_id: str | None = None  # ID of the schedule whose run is going on
        self._backup_slots = asyncio.Semaphore(BACKUP_PARALLEL)  # devices a backup run reads at the same time
        # device ID -> its scheduled installation that is due and being carried out or
        # waiting for running work (the plan stays on the device until it starts)
        self._plans_due: dict[str, dict[str, Any]] = {}
        # Start of the app: a job whose time lies before it was missed (never made up for)
        self.started = time.time()

    # ------------------------------------------------------------------------ Start of the app

    async def start_timetable(self) -> None:
        """At the start: a beta version provided while beta firmware is switched off now
        is withdrawn (the device shows "Not checked" until its next check; a scheduled
        installation of it lapses). Also completes the timetable fields of every
        schedule (next run) and strikes device IDs no longer listed from the schedules
        (and deletes the stored default-configuration passwords of such IDs)."""
        if not self.beta_firmware:
            for device_id, dev in self.devices.items():
                if dev.get("beta") and (dev.get("status") in PENDING or dev.get("file")):
                    await self._withdraw_beta(device_id, dev)
        self._strike_devices({k for s in self.schedules if isinstance(s.get("devices"), list)
                              for k in s["devices"] if k not in self.devices}, self._names(), SCHEDULE_USER)
        now = time.time()
        for item in self.schedules:
            if item.get("on") and not isinstance(item.get("next"), (int, float)):
                item["next"] = timetable.next_run(item, now, self.tz)
        if not self.keys_stored:  # switched off while the app did not run (settings file)
            self._drop_keys(APP_USER)
            self._pause_native(APP_USER)
        if not self.default_config_passwords_kept:  # the same for the passwords of default configurations
            self._drop_default_passwords(APP_USER)
        else:  # a password of a device no longer listed has nothing left to serve
            for device_id in [k for k in self.default_config_passwords.entries if k not in self.devices]:
                self._forget_default_password(device_id)
        self.save()

    @staticmethod
    def _native(item: dict[str, Any]) -> bool:
        """True for a schedule of device backups."""
        return item.get("action") == "backup" and item.get("backup_type") == "native"

    def _check_type(self, clean: dict[str, Any]) -> None:
        """Device backups in a schedule only while their keys are stored (ValueError)."""
        if self._native(clean) and not self.keys_stored:
            raise ValueError(
                "Device backups in a schedule need the setting “Store keys of device backups” (Settings → Backups)"
            )

    def options_saved(self, changed: list[str], user: str) -> None:
        """See Backups.options_saved; switching the key storage off also pauses the
        schedules of device backups."""
        super().options_saved(changed, user)
        if "backup_keys_store" in changed and not self.keys_stored:
            self._pause_native(user)

    def _pause_native(self, user: str) -> None:
        """Switch off every schedule of device backups that is on (paused: "keys", shown
        with NO_KEYS_TEXT); logged as a change."""
        paused = False
        for item in self.schedules:
            if self._native(item) and item.get("on"):
                item.update(on=False, next=None, paused="keys")
                self.events.add(
                    "schedule", event="changed", name=item.get("name"), changes=[f"Paused – {NO_KEYS_TEXT}"], user=user
                )
                log.info("Schedule %s paused: %s", item.get("name"), NO_KEYS_TEXT)
                paused = True
        if paused:
            self.save()
            self.timetable_changed.set()

    async def _withdraw_beta(self, device_id: str, dev: Device) -> None:
        """Withdraw the provided beta version of a device (option switched off)."""
        version = dev.get("pending_version") or dev.get("offer_version")
        plan = dev.pop("planned", None)
        dev.update(
            status=STATUS_SKIPPED,
            message="Beta version withdrawn – beta firmware is switched off in the settings",
            offer_version=None,
            offer_source=None,
            file=None,
            sha256=None,
            size=None,
            source_url=None,
        )
        for key in ("beta", "install_failed", "updated", "hold", "offer_date", "step_target"):
            dev.pop(key, None)
        self.events.add(
            "device", severity="warning", action="beta_withdrawn", device=dev.get("name"), version=version
        )
        if plan:
            await self._plan_lapsed(device_id, dev, plan, "beta firmware is switched off in the settings")
        self.cleanup_firmware()

    # ----------------------------------------------------------------- Timetable loop (main.py)

    def _late(self, planned: float, now: float) -> str | None:
        """Why a job due at `planned` and started at `now` counts as missed (None: on
        time). Nothing is made up for: a time before the start of the app is missed."""
        if planned < self.started:
            return "the app was not running at that time"
        if now - planned > LATE_SLACK_S:
            return f"the app started it {round(now - planned)} s late"
        return None

    def due_in(self, now: float) -> float:
        """Seconds until the next scheduled installation or schedule run (inf: none);
        plans already being carried out do not count."""
        times = [
            float(d["planned"]["at"])
            for k, d in self.devices.items()
            if d.get("planned") and self._plans_due.get(k) is not d["planned"]
        ]
        times += [float(s["next"]) for s in self.schedules if s.get("on") and isinstance(s.get("next"), (int, float))]
        return max(0.0, min(times) - now) if times else float("inf")

    def start_due(self, now: float) -> None:
        """Start every job whose time has come, each as its own task: scheduled
        installations first (a schedule run due at the same time then waits for them),
        then the schedules. A job is marked synchronously, so it starts only once."""
        for device_id, dev in list(self.devices.items()):
            plan = dev.get("planned")
            if plan and float(plan["at"]) <= now and self._plans_due.get(device_id) is not plan:
                self._plans_due[device_id] = plan
                self._spawn(self._run_plan(device_id, plan, now))
        for item in self.schedules:
            planned = item.get("next")
            if not item.get("on") or not isinstance(planned, (int, float)) or planned > now:
                continue
            item["next"] = timetable.next_run(item, max(now, float(planned)), self.tz)
            self.save()
            self._spawn(self._due_schedule(str(item["id"]), float(planned), now))

    def _spawn(self, coro: Any) -> None:
        """Run a job of the timetable as task (kept until it ends, cancelled by stop_timetable)."""
        task = asyncio.create_task(coro)
        self._timetable_tasks.add(task)
        task.add_done_callback(self._timetable_tasks.discard)

    async def stop_timetable(self) -> None:
        """Cancel running jobs of the timetable (app stop)."""
        tasks = list(self._timetable_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ---------------------------------------------------------------- Scheduled installations

    def plan_block(self, device_id: str) -> str | None:
        """Why the provided update of the device cannot be scheduled ("Install at") besides
        install_blocker (BLOCK_* code, state field plan_blocker), else None: a device removed
        from Home Assistant – its plan would lapse at its time (see _plan_invalid)."""
        return BLOCK_REMOVED if (self.devices.get(device_id) or {}).get("removed") else None

    def plan_install(
        self, device_id: str, sha: str, at_text: object, user: str, restart_first: bool = False
    ) -> float:
        """Schedule the approved installation of the provided update for a time
        "YYYY-MM-DDTHH:MM" (local time of Home Assistant, at most 7 days ahead).
        Replaces an earlier plan of the device. Returns the epoch of the time; raises
        ValueError (time) or ShellyError (approval no longer valid, plan_block)."""
        at = timetable.install_time(at_text, time.time(), self.tz)
        blocker = self.plan_block(device_id)
        if blocker:
            raise ShellyError(BLOCKER_TEXTS[blocker])
        if not self.approval_matches(device_id, sha):
            raise ShellyError("Approval does not match the provided update (anymore)")
        dev = self.devices[device_id]
        dev["planned"] = {
            "at": int(at),
            "by": user,
            "on": int(time.time()),
            "sha256": sha,
            "version": dev.get("version"),
            "target": dev.get("pending_version"),
            "beta": bool(dev.get("beta")),
            "restart": bool(restart_first),
            # approved with the risk acknowledgment of a store fallback (see _plan_invalid)
            "fallback_ack": bool(dev.get("store_fallback")),
        }
        self.events.add(
            "install",
            event="scheduled",
            device=dev.get("name"),
            type=dev.get("type"),
            old=dev.get("version"),
            new=dev.get("pending_version"),
            user=user,
            at=timetable.local_text(at, self.tz),
            beta=True if dev.get("beta") else None,
        )
        log.info("%s: installation of %s scheduled for %s by %s", dev.get("name"), dev.get("pending_version"),
                 timetable.local_text(at, self.tz), user)
        self.save()
        self.timetable_changed.set()
        return at

    def cancel_plan(self, device_id: str, user: str, reason: str = "cancelled") -> bool:
        """Cancel the scheduled installation of a device (reason: "cancelled" or
        "installed_now"). False if there is none."""
        dev = self.devices.get(device_id) or {}
        plan = dev.pop("planned", None)
        if not plan:
            return False
        self.events.add(
            "install",
            event="plan_cancelled",
            device=dev.get("name"),
            type=dev.get("type"),
            old=plan.get("version"),
            new=plan.get("target"),
            user=user,
            at=_clock(plan.get("at"), self.tz),
            detail="Installed now instead" if reason == "installed_now" else None,
        )
        self.save()
        self.timetable_changed.set()
        return True

    def _plan_waits_for(self, device_id: str) -> str | None:
        """Running work a due scheduled installation waits for (None: nothing): the full
        check, a schedule run or work on the device itself (device_busy: an installation,
        a check, Reload Device Info, a restore, a restart from the app, a write of its
        settings; a code without a text of its own reads PLAN_WAIT_OTHER)."""
        if self.checking:
            return "a full check was running"
        if self.schedule_running is not None:
            return f"the schedule “{self.schedule_running}” was running"
        busy = self.device_busy(device_id)
        return PLAN_WAIT_TEXTS.get(busy, PLAN_WAIT_OTHER) if busy else None

    def _plan_invalid(self, device_id: str, dev: Device, plan: dict[str, Any]) -> str | None:
        """Why a scheduled installation no longer fits its approval (None: it does):
        the device runs another version, is ignored or removed from Home Assistant, its
        certificate needs the user's review (needs_review: not trusted yet, changed or
        HTTPS switched off – "Install now" is refused then as well), another Shelly answers
        at its address (PLAN_OTHER_DEVICE, see _review_plans), the file is now offered
        without the confirmation of the update server (store fallback – kept only by a plan
        approved with the risk acknowledgment) or the approved file is no longer provided."""
        if dev.get("version") != plan.get("version"):
            return f"the device runs {plain(dev.get('version'), 64) or 'another version'} now"
        if dev.get("removed"):
            return "the device was removed from Home Assistant"
        if dev.get("ignored"):
            return "the device is ignored"
        if needs_review(dev):
            return "the certificate of the Shelly needs your review"
        if _other_device(dev):
            return PLAN_OTHER_DEVICE
        if dev.get("store_fallback") and not plan.get("fallback_ack"):
            return "the update server could not confirm the file"
        if not self.approval_matches(device_id, str(plan.get("sha256"))):
            return "the approved file is no longer provided"
        return None

    def _plan_blocker(self, device_id: str, dev: Device, plan: dict[str, Any]) -> str | None:
        """Why a due scheduled installation cannot be carried out (None: it can)."""
        if self.download_base_issue:
            return "installations are disabled (download base URL)"
        if plan.get("beta") and not self.beta_firmware:
            return "beta firmware is switched off in the settings"
        return self._plan_invalid(device_id, dev, plan)

    def _take_plan(self, device_id: str, plan: dict[str, Any]) -> Device | None:
        """Take a due plan off its device; None if it is no longer there (cancelled,
        replaced, lapsed after a check, installed now or the device left the list)."""
        dev = self.devices.get(device_id)
        if dev is None or dev.get("planned") is not plan:
            return None
        dev.pop("planned")
        self.save()
        self.timetable_changed.set()
        return dev

    async def _run_plan(self, device_id: str, plan: dict[str, Any], now: float) -> None:
        """Carry out a due scheduled installation: missed if it is late (see _late);
        waits up to RUN_WAIT_S for running work (the plan stays on the device and can
        still be cancelled), then installs or lapses."""
        try:
            missed = self._late(float(plan["at"]), now)
            if missed:
                if (dev := self._take_plan(device_id, plan)) is not None:
                    await self._plan_lapsed(device_id, dev, plan, missed, missed=True)
                return
            deadline = time.monotonic() + RUN_WAIT_S
            while True:
                current = self.devices.get(device_id)
                if current is None or current.get("planned") is not plan:
                    return  # cancelled, replaced or lapsed meanwhile
                waits_for = self._plan_waits_for(device_id)
                if waits_for is None:
                    break
                if time.monotonic() >= deadline:
                    if (dev := self._take_plan(device_id, plan)) is not None:
                        reason = f"{waits_for} for more than {RUN_WAIT_S // 60} minutes"
                        await self._plan_lapsed(device_id, dev, plan, reason)
                    return
                await asyncio.sleep(RUN_WAIT_POLL_S)
            if (dev := self._take_plan(device_id, plan)) is None:
                return
            await self._install_planned(device_id, dev, plan)
        finally:
            if self._plans_due.get(device_id) is plan:
                del self._plans_due[device_id]

    async def _install_planned(self, device_id: str, dev: Device, plan: dict[str, Any]) -> None:
        """Install a scheduled installation (taken off the device); one notification
        with the result."""
        blocker = self._plan_blocker(device_id, dev, plan)
        if blocker:
            await self._plan_lapsed(device_id, dev, plan, blocker)
            return
        restart_first = bool(plan.get("restart")) and bool(dev.get("install_failed"))
        self.notify_muted.add(device_id)  # the result is notified below, once
        try:
            ok = await self.install(
                device_id, str(plan["sha256"]), approved_by=f"{plan.get('by')} (scheduled)", restart_first=restart_first
            )
        finally:
            self.notify_muted.discard(device_id)
        name = markdown_text(dev.get("name"), 120)
        if ok:
            text = f"{name}: {markdown_text(plan.get('target'))} installed as scheduled."
        else:
            text = (
                f"{name}: the scheduled installation of {markdown_text(plan.get('target'))} failed – "
                f"{markdown_text(dev.get('message'), 300)}"
            )
        await self.notify(NOTIFY_TITLE_PLAN, text, f"sfm_planned_{device_id}")

    async def _plan_lapsed(
        self, device_id: str, dev: Device, plan: dict[str, Any], reason: str, missed: bool = False
    ) -> None:
        """A scheduled installation that is not carried out (missed: its time passed
        unused): log warning and Home Assistant notification. The device keeps its
        provided file."""
        at = _clock(plan.get("at"), self.tz)
        self.events.add(
            "install",
            severity="warning",
            event="plan_missed" if missed else "plan_lapsed",
            device=dev.get("name"),
            type=dev.get("type"),
            old=plan.get("version"),
            new=plan.get("target"),
            user=plan.get("by"),
            at=at,
            detail=reason,
        )
        log.warning("%s: scheduled installation (%s) not started: %s", dev.get("name"), at, reason)
        self.save()
        await self.notify(
            NOTIFY_TITLE_PLAN,
            f"{markdown_text(dev.get('name'), 120)}: the installation of {markdown_text(plan.get('target'))} "
            f"scheduled for {markdown_text(at)} was {'missed' if missed else 'not started'} – "
            f"{markdown_text(reason, 300)}.",
            f"sfm_planned_{device_id}",
        )

    def _review_plans(self) -> None:
        """After a check: a plan that no longer fits its approval (see _plan_invalid)
        lapses at once (logged and notified; notified at its time would be too late
        to act on). Exception: another Shelly at the device's address (PLAN_OTHER_DEVICE)
        leaves the entry with its plan as it is; a check, or a Reload Device Info that
        finds the device itself again (its state from before comes back, see
        own_shelly_answered), before the time lets it run, otherwise it lapses at its time."""
        for device_id, dev in self.devices.items():
            plan = dev.get("planned")
            if not plan:
                continue
            reason = self._plan_invalid(device_id, dev, plan)
            if reason and reason != PLAN_OTHER_DEVICE:
                dev.pop("planned")
                self._spawn(self._plan_lapsed(device_id, dev, plan, reason))
                self.timetable_changed.set()

    async def scan(self, automatic: bool = False, user: str | None = None, trigger: str | None = None) -> bool:
        """Full check (see Checks.scan); scheduled installations are reviewed afterwards.
        An automatic check due while a schedule runs waits up to RUN_WAIT_S for the end
        of the run; if it still runs then, the check is skipped (logged by Checks.scan)."""
        if automatic and self.schedule_running is not None:
            log.info("Scheduled check waits for the schedule “%s”", self.schedule_running)
            deadline = time.monotonic() + RUN_WAIT_S
            while self.schedule_running is not None:
                if time.monotonic() >= deadline:
                    break  # still running: Checks.scan skips the check and logs why
                await asyncio.sleep(RUN_WAIT_POLL_S)
        try:
            return await super().scan(automatic=automatic, user=user, trigger=trigger)
        finally:
            self._review_plans()

    async def check_device(self, device_id: str, user: str | None = None, trigger: str = "device") -> dict[str, Any]:
        """Single-device check (see Checks.check_device); its plan is reviewed afterwards."""
        try:
            return await super().check_device(device_id, user=user, trigger=trigger)
        finally:
            self._review_plans()

    def _forgotten_device(self, device_id: str, name: str, user: str) -> None:
        """See DeviceSettings._forgotten_device: the device is struck from the schedules that name it."""
        super()._forgotten_device(device_id, name, user)
        self._strike_devices({device_id}, {**self._names(), device_id: name}, user)

    def _moved_device(self, old: str, new: str) -> None:
        """A device back in Home Assistant with a new ID (see Checks._readopt_removed):
        the schedules that name it follow the new ID."""
        super()._moved_device(old, new)
        for item in self.schedules:
            devices = item.get("devices")
            if isinstance(devices, list) and old in devices:
                item["devices"] = list(dict.fromkeys(new if k == old else k for k in devices))
                log.info("Schedule %s: device ID of %s updated", item.get("name"), self._names().get(new, "?"))
        self.timetable_changed.set()

    # ---------------------------------------------------------------------------- Schedules

    def _strike_devices(self, gone: set[str], names: dict[str, str], user: str) -> None:
        """Strike devices that are no longer listed from the schedules that name them
        (logged as a change); a schedule left without a device is switched off – the
        user chooses again."""
        if not gone:
            return
        for item in self.schedules:
            devices = item.get("devices")
            if not isinstance(devices, list) or not gone.intersection(devices):
                continue
            before = dict(item)
            item["devices"] = [k for k in devices if k not in gone]
            if not item["devices"] and item.get("on"):
                item["on"] = False
                item["next"] = None
            found = timetable.changes(before, item, names)
            self.events.add("schedule", event="changed", name=item.get("name"), changes=found, user=user)
            log.info("Schedule %s: %s", item.get("name"), "; ".join(found))
        self.save()
        self.timetable_changed.set()

    def _schedule(self, sid: str) -> dict[str, Any]:
        """The schedule with this ID; KeyError if there is none."""
        for item in self.schedules:
            if item.get("id") == sid:
                return item
        raise KeyError(sid)

    def _names(self) -> dict[str, str]:
        """HA device ID -> device name (log texts)."""
        return {k: str(d.get("name") or "?") for k, d in self.devices.items()}

    def create_schedule(self, data: object, user: str) -> dict[str, Any]:
        """Add a schedule (fields see timetable.validate); logged."""
        if len(self.schedules) >= timetable.MAX_SCHEDULES:
            raise ValueError(f"At most {timetable.MAX_SCHEDULES} schedules")
        clean = timetable.validate(data, set(self.devices))
        self._check_type(clean)
        now = time.time()
        item: dict[str, Any] = {
            "id": timetable.new_id({str(s.get("id")) for s in self.schedules}),
            **clean,
            "anchor": timetable.anchor_for(clean["time"], now, self.tz) if clean["repeat"]["kind"] == "every" else None,
            "last": None,
        }
        item["next"] = timetable.next_run(item, now, self.tz)
        self.schedules.append(item)
        self.events.add(
            "schedule",
            event="created",
            name=item["name"],
            action=timetable.ACTIONS[item["action"]],
            repeat=timetable.repeat_text(item),
            devices=timetable.devices_text(item["devices"], self._names()),
            user=user,
        )
        self.save()
        self.timetable_changed.set()
        return item

    def update_schedule(self, sid: str, data: object, user: str) -> dict[str, Any]:
        """Change a schedule; the changed fields are logged. A new time or repeat rule
        starts "every n days" anew from the next run."""
        item = self._schedule(sid)
        clean = timetable.validate(data, set(self.devices))
        self._check_type(clean)
        found = timetable.changes(item, clean, self._names())
        now = time.time()
        timing = item.get("time") != clean["time"] or item.get("repeat") != clean["repeat"]
        if clean["repeat"]["kind"] != "every":
            item["anchor"] = None
        elif timing or not item.get("anchor"):
            item["anchor"] = timetable.anchor_for(clean["time"], now, self.tz)
        item.update(clean)
        item.pop("paused", None)
        item["next"] = timetable.next_run(item, now, self.tz)
        if found:
            self.events.add("schedule", event="changed", name=item["name"], changes=found, user=user)
        self.save()
        self.timetable_changed.set()
        return item

    def delete_schedule(self, sid: str, user: str) -> None:
        """Delete a schedule (a run going on finishes); logged."""
        item = self._schedule(sid)
        self.schedules = [s for s in self.schedules if s is not item]
        self.events.add("schedule", event="deleted", name=item.get("name"), user=user)
        self.save()
        self.timetable_changed.set()

    def run_blocker(self) -> str | None:
        """Why a schedule run cannot start now (BLOCK_* code, None: it can) – the rule of
        "Run now" (state field run_blocker), of reserve_schedule_run and of a due run, which
        waits for it: another run, the full check, installations, single-device checks, Reload
        Device Info, a restore, a backup run, a store import, the first-start question."""
        if self.schedule_running is not None:
            return BLOCK_SCHEDULE
        if self.checking:
            return BLOCK_SCANNING
        if self.installing:
            return BLOCK_INSTALLING
        if self.device_checks:
            return BLOCK_CHECKING
        if self.reloading:
            return BLOCK_RELOADING
        if self.restoring:
            return BLOCK_RESTORING
        if self.backup_job is not None and not self.backup_job["finished"]:
            return BLOCK_BACKUP_RUN
        if self._import_storing:
            return BLOCK_STORE_IMPORT
        if self.first_start_open:
            return BLOCK_FIRST_START
        return None

    def _run_block_text(self, code: str) -> str:
        """The reason of a run_blocker code in the refusal and in the log of a missed run."""
        return {
            BLOCK_SCHEDULE: f"the schedule “{self.schedule_running}” is running",
            BLOCK_SCANNING: "a full check is running",
            BLOCK_INSTALLING: "installations are running",
            BLOCK_CHECKING: "single-device checks are running",
            BLOCK_RELOADING: "device info is being reloaded",
            BLOCK_RESTORING: "a backup is being restored",
            BLOCK_BACKUP_RUN: "a backup run is in progress",
            BLOCK_STORE_IMPORT: "a store import is running",
            BLOCK_FIRST_START: "first start",
        }[code]

    def reserve_schedule_run(self, sid: str) -> dict[str, Any]:
        """"Run now": reserve the run synchronously (ShellyError if something else runs,
        KeyError for an unknown schedule)."""
        item = self._schedule(sid)
        if self.first_start_open:
            raise ShellyError("Not before the first-start question is answered")
        code = self.run_blocker()
        if code:
            raise ShellyError(f"Not possible now – {self._run_block_text(code)}")
        if self._native(item) and not self.keys_stored:
            raise ShellyError(f"Not possible now – {NO_KEYS_TEXT}")
        self.schedule_running = str(item["name"])
        self._running_id = sid
        return item

    async def run_schedule_now(self, sid: str, user: str) -> None:
        """Run a reserved schedule now (see reserve_schedule_run)."""
        try:
            item = self._schedule(sid)
        except KeyError:
            self.schedule_running = self._running_id = None
            return
        await self._run(item, trigger="manual", user=user)

    async def _due_schedule(self, sid: str, planned: float, now: float) -> None:
        """A schedule whose time has come: missed if the app was not running then;
        otherwise it waits up to RUN_WAIT_S for running work, then runs."""
        try:
            item = self._schedule(sid)
        except KeyError:
            return  # deleted meanwhile
        late = self._late(planned, now)
        if late:
            self._missed(item, planned, late)
            return
        deadline = time.monotonic() + RUN_WAIT_S
        while (code := self.run_blocker()) is not None:
            if time.monotonic() >= deadline:
                self._missed(item, planned, f"{self._run_block_text(code)} for more than {RUN_WAIT_S // 60} minutes")
                return
            await asyncio.sleep(RUN_WAIT_POLL_S)
        if item not in self.schedules or not item.get("on") or (self._native(item) and not self.keys_stored):
            return  # deleted, switched off or paused while waiting
        self.schedule_running = str(item["name"])
        self._running_id = sid
        await self._run(item, trigger="schedule", user=SCHEDULE_USER)

    def _missed(self, item: dict[str, Any], planned: float, reason: str) -> None:
        """A run the app missed: log warning only, "Missed" in the tab."""
        at = timetable.local_text(planned, self.tz)
        self.events.add(
            "schedule",
            severity="warning",
            event="missed",
            name=item.get("name"),
            action=timetable.ACTIONS.get(str(item.get("action")), "?"),
            at=at,
            detail=reason,
            user=SCHEDULE_USER,
        )
        log.warning("Schedule %s (%s) missed: %s", item.get("name"), at, reason)
        item["last"] = {"at": int(planned), "severity": "missed", "text": f"Missed – {reason}", "reason": reason}
        self.save()

    def _targets(self, item: dict[str, Any]) -> tuple[list[str], list[dict[str, str]]]:
        """Devices of a run and those left out (with the reason)."""
        action = str(item["action"])
        areas = {device_id: dev.get("area") for device_id, dev in self.devices.items()}
        chosen = timetable.chosen_devices(item.get("devices"), areas)
        setting = timetable.SETTING_ACTIONS.get(action, (None, None))[0]
        targets: list[str] = []
        left: list[dict[str, str]] = []
        for device_id in chosen:
            dev = self.devices.get(device_id)
            reason = None
            if dev is None:
                reason = "no longer listed"
            elif dev.get("removed"):
                reason = "removed from Home Assistant"
            elif dev.get("ignored"):
                reason = "ignored"
            elif dev.get("battery") and action != "backup":
                reason = "battery device"  # a backup run tries it: it may be awake
            elif device_id in self.installing or dev.get("status") == STATUS_INSTALLING:
                reason = "installation running"
            elif device_id in self.device_checks or device_id in self.reloading:
                reason = "being checked"
            elif device_id in self.restoring:
                reason = "backup being restored"
            elif device_id in self.restarting:
                reason = "restarting"
            elif not dev.get("origin") or not dev.get("gen"):
                reason = "never checked"
            elif setting == "ble" and dev.get("gen") == 1:
                reason = "Gen1 (no Bluetooth switch)"
            elif setting == "ble" and dev.get(setting) == AUTO:
                reason = "Bluetooth automatic (firmware 2.0+, no switch)"
            elif setting and dev.get(setting) == UNSUPPORTED:
                reason = "no Bluetooth switch" if setting == "ble" else "no cloud switch"
            elif self._native(item) and self._freshly_installed(dev):
                reason = FRESH_INSTALL_TEXT
            if reason:
                name = str(dev.get("name") or "?") if dev else "?"
                left.append({"device": name, "reason": reason})
            else:
                targets.append(device_id)
        return targets, left

    @staticmethod
    def _freshly_installed(dev: Device) -> bool:
        """The installation of this device was confirmed less than FRESH_INSTALL_S ago and a
        device backup, which restarts it, would make its firmware (FINAL_ON_RESTART or later)
        final. False for a device that gets an app backup without a restart anyway (battery)
        and without a known time (installed_at)."""
        at = dev.get("installed_at")
        if not usable_time(at) or not 0 <= time.time() - at < FRESH_INSTALL_S:
            return False
        if not shelly_backup.native_capable(dev.get("gen"), dev.get("version"), dev.get("battery")):
            return False
        return parse_version(dev.get("version"))[:3] >= FINAL_ON_RESTART

    async def _act(
        self,
        device_id: str,
        action: str,
        user: str,
        schedule_name: str | None = None,
        native_slots: asyncio.Semaphore | None = None,
    ) -> dict[str, str]:
        """The action of a schedule on one device: {"device", "result", "detail"}
        with result ok / unreachable / refused. Backup: also unchanged (the device
        reports the settings of its newest backup: nothing is stored) and asleep (a
        battery device that did not answer), plus "severity" of the device (see
        Backups._backup_result). Device backups (native_slots given): never unchanged;
        "kind" of the stored backup and "fallback" of an app backup made instead."""
        dev = self.devices.get(device_id) or {}
        name = str(dev.get("name") or "?")
        if action == "backup" and native_slots is not None:
            native, _key = await self._native_result(
                device_id, "schedule", schedule_name, user, self._backup_slots, native_slots, keys_required=True
            )  # the keys are stored: no key comes back (refused once they are no longer stored)
            found = {
                "device": name,
                "result": "ok" if native["result"] == RESULT_STORED else str(native["result"]),
                "detail": str(native.get("detail") or native["result"]),
                "severity": str(native["severity"]),
            }
            found.update({k: str(native[k]) for k in ("kind", "fallback") if native.get(k)})
            return found
        if action == "backup":
            async with self._backup_slots:
                outcome = await self._backup_result(
                    device_id, "schedule", schedule_name, user, only_changed=True, log_entry=False
                )
            result = "ok" if outcome["result"] == RESULT_STORED else str(outcome["result"])
            return {
                "device": name,
                "result": result,
                "detail": str(outcome.get("detail") or outcome["result"]),
                "severity": str(outcome["severity"]),
            }
        try:
            if action == "restart":
                await self.restart_device(device_id)
                return {"device": name, "result": "ok", "detail": "restarted"}
            setting, value = timetable.SETTING_ACTIONS[action]
            _, restart, verified, not_applied = await self.change_settings(
                device_id, {setting: value}, user, log_entry=False
            )
            if not_applied:
                return {"device": name, "result": "refused", "detail": "not applied by the Shelly"}
            detail = "switched on" if value else "switched off"
            if restart:  # the change takes effect only after a restart
                await self.restart_device(device_id, identified=True)  # compared by change_settings just before
                detail += ", restarted"
            if not verified:
                detail += ", not read back"
            return {"device": name, "result": "ok", "detail": detail}
        except (TimeoutError, aiohttp.ClientConnectionError, OSError) as err:
            return {"device": name, "result": "unreachable", "detail": error_text(err, 200) or type(err).__name__}
        except (ShellyError, aiohttp.ClientError, ValueError, KeyError) as err:
            return {"device": name, "result": "refused", "detail": error_text(err, 200) or type(err).__name__}
        except Exception as err:
            # An error no code path expects must not end the run without its log entry
            log.exception("%s: unexpected error in a schedule run", name)
            return {"device": name, "result": "refused", "detail": unexpected_text(err)}

    async def _run(self, item: dict[str, Any], trigger: str, user: str) -> None:
        """One run of a schedule (schedule_running is already set)."""
        started = time.monotonic()
        action = str(item["action"])
        targets: list[str] = []
        left: list[dict[str, str]] = []
        results: list[dict[str, str]] = []
        try:
            targets, left = self._targets(item)
            if action == "restart":
                log.info(
                    "Schedule %s: restart of %d device(s), %s", item.get("name"), len(targets),
                    f"{item.get('pause')} s pause between devices" if item.get("pause") else "all at once",
                )
            if action == "restart" and item.get("pause"):
                for index, device_id in enumerate(targets):
                    if index:
                        await asyncio.sleep(int(item["pause"]))
                    results.append(await self._act(device_id, action, user))
            else:
                name = str(item.get("name") or "")
                native = asyncio.Semaphore(self.native_parallel) if self._native(item) else None
                results = list(await asyncio.gather(*(self._act(d, action, user, name, native) for d in targets)))
            chosen = len(targets) + len(left)
            self._record_run(item, trigger, user, results, left, time.monotonic() - started, chosen)
            # A sleeping battery device has not failed: it is backed up when a run reaches it awake
            failed = [r for r in results if r["result"] not in ("ok", "unchanged", "asleep")]
            if failed:
                names = ", ".join(markdown_text(r["device"], 120) for r in failed[:20])
                more = f" and {len(failed) - 20} more" if len(failed) > 20 else ""
                await self.notify(
                    f"Shelly schedule “{plain(item.get('name'), 64)}”",
                    f"{len(failed)} of {chosen} device(s) not reached or refused the action: {names}{more}.\n\n"
                    "Details in the Logs tab of the “Shelly Firmware” panel.",
                    f"sfm_schedule_{item.get('id')}",
                )
        except asyncio.CancelledError:
            # App stop during the run (a pause may last minutes): logged with what was done
            chosen = len(targets) + len(left)
            self._record_run(item, trigger, user, results, left, time.monotonic() - started, chosen, interrupted=True)
            raise
        finally:
            self.schedule_running = self._running_id = None
            self.save()

    def _record_run(
        self,
        item: dict[str, Any],
        trigger: str,
        user: str,
        results: list[dict[str, str]],
        left: list[dict[str, str]],
        duration: float,
        chosen: int,
        interrupted: bool = False,
    ) -> None:
        """Log entry and "Last run" of a finished run; "n of m" counts all chosen
        devices, the left-out ones included. interrupted: the app stopped during the
        run (results holds the devices done until then). Backup: a battery device that
        was asleep is counted on its own ("1 asleep", as in "Back up now") and does not
        change the severity of the run; "left out" are the devices the run did not try
        (the same as "left out at the moment" in the Schedules tab before the run)."""
        action = str(item["action"])
        asleep = sum(1 for r in results if r["result"] == "asleep")
        awake = [r for r in results if r["result"] != "asleep"]
        done = sum(1 for r in results if r["result"] == "ok")
        unchanged = sum(1 for r in results if r["result"] == "unchanged")
        unreachable = sum(1 for r in results if r["result"] == "unreachable")
        refused = sum(1 for r in results if r["result"] == "refused")
        verb = "restarted" if action == "restart" else "switched"
        if not results and chosen <= len(left):
            parts = ["No device to run on"]
        elif action == "backup" and self._native(item):
            native = sum(1 for r in results if r.get("kind") == "native")
            parts = [f"{done} stored ({native} device backups, {done - native} app backups)"]
            if asleep:
                parts.append(f"{asleep} asleep")
            parts.append(f"{unreachable + refused} not backed up")
        elif action == "backup":
            parts = [f"{done} stored", f"{unchanged} unchanged"]
            if asleep:
                parts.append(f"{asleep} asleep")
            parts.append(f"{unreachable + refused} not backed up")
        else:
            parts = [f"{done} of {chosen} {verb}"]
            if unreachable:
                parts.append(f"{unreachable} not reachable")
            if refused:
                parts.append(f"{refused} refused")
        if left:
            parts.append(f"{len(left)} left out")
        if interrupted:
            parts.append("interrupted – the app stopped")
        text = " · ".join(parts)
        severity = "success" if awake and done + unchanged == len(awake) and not interrupted else "warning"
        if action == "backup":  # a device that should have answered makes the run an error
            severity = worst(severity, *(r.get("severity", "success") for r in awake))
        self.events.add(
            "schedule",
            severity=severity,
            event="run",
            name=item.get("name"),
            action=timetable.ACTIONS.get(action, action),
            type="native" if self._native(item) else None,
            trigger=trigger,
            devices=len(results),
            done=done,
            duration=round(duration),
            result=text,
            findings=results or None,
            left_out=left or None,
            interrupted=True if interrupted else None,
            user=user,
        )
        log.info("Schedule %s (%s): %s", item.get("name"), trigger, text)
        item["last"] = {
            "at": int(time.time()),
            "severity": severity,
            "text": text,
            "counts": {
                "done": done,
                "total": chosen,  # chosen devices, left-out ones included
                "run": len(results),  # devices the action ran on
                "unchanged": unchanged,  # backup: devices whose settings did not change
                "asleep": asleep,  # backup: battery devices that did not answer
                "unreachable": unreachable,
                "refused": refused,
                "left": len(left),
                "interrupted": interrupted,
                "native": sum(1 for r in results if r.get("kind") == "native") if self._native(item) else None,
            },
        }

    # --------------------------------------------------------------------------------- Views

    def planned_view(self, dev: Device) -> dict[str, Any] | None:
        """The scheduled installation of a device for the UI (no SHA-256)."""
        plan = dev.get("planned")
        if not plan:
            return None
        return {
            "at": plan.get("at"),
            "at_text": _clock(plan.get("at"), self.tz),
            "by": plan.get("by"),
            "on": plan.get("on"),
            "on_text": _clock(plan.get("on"), self.tz),
            "version": plan.get("version"),
            "target": plan.get("target"),
            "beta": bool(plan.get("beta")),
        }

    def schedules_view(self) -> list[dict[str, Any]]:
        """Schedules for the Schedules tab."""
        names = self._names()
        views = []
        for item in self.schedules:
            devices = item.get("devices")
            targets, left = self._targets(item)
            last = item.get("last") if isinstance(item.get("last"), dict) else None
            views.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "on": bool(item.get("on")),
                    "action": item.get("action"),
                    "pause": item.get("pause"),
                    "backup_type": item.get("backup_type"),
                    "paused": item.get("paused"),  # "keys": switched off by the app (key storage off)
                    "time": item.get("time"),
                    "repeat": item.get("repeat"),
                    "devices": devices,
                    "devices_text": timetable.devices_text(devices, names),
                    "count": len(targets),
                    "left_out": len(left),
                    "next": item.get("next") if item.get("on") else None,
                    "next_text": _clock(item.get("next"), self.tz) if item.get("on") else None,
                    "last": {**last, "at_text": _clock(last.get("at"), self.tz)} if last else None,
                    "running": self._running_id is not None and self._running_id == item.get("id"),
                }
            )
        return views

