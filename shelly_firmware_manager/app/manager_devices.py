"""Manager, layer 4 of 9: reading and changing a single Shelly – identity, settings,
feature states, restart and the device password. The device password can also be
stored or set on several devices in one step (set_passwords): each device is still
set, verified, stored and logged on its own. One setting (BULK_SETTINGS) can be changed
on multiple devices in one step (set_settings): each device is set and read back on its
own, the run writes one log entry for all its devices.

Nothing here looks for firmware: these are local device operations only.
"""

import asyncio
import logging
import time
from typing import Any

import aiohttp
import shelly
from credentials import GEN2_FIXED_USER, MAX_GEN1_PASSWORD, max_password, validate_password, validate_username
from manager_core import (
    ACTIVITY_RELOADING,
    BATTERY_FROM_DEVICE,
    BLOCK_OTHER_SHELLY,
    BLOCK_REMOVED,
    BLOCKER_TEXTS,
    CERT_TRUSTING,
    CERTIFICATE_ERRORS,
    HEALTH_BLOCK_TEXTS,
    STATUS_ASLEEP,
    STATUS_AVAILABLE,
    STATUS_CURRENT,
    STATUS_INSTALLING,
    STATUS_READY,
    STATUS_UNCLEAR,
    Device,
    own_shelly_answered,
    refuse_other,
    severity_of,
    unexpected_text,
)
from manager_transfer import Transfers
from shelly import (
    ANOTHER_SHELLY,
    AUTO,
    UNSUPPORTED,
    AuthBlockedError,
    AuthError,
    DeviceAuth,
    HttpsRequiredError,
    OtherDeviceError,
    ShellyError,
    clip,
    error_text,
)

log = logging.getLogger("sfm.manager")

PASSWORD_MODES = ("store", "enable", "change", "remove", "forget")

BULK_MODES = ("store", "set")  # several devices: store the existing password, or set one (enable or change)

# Why a password action for several devices leaves a device out (besides the BLOCK_* codes)
BULK_UNKNOWN = "unknown_state"  # the protection state of the device is not known
BULK_UNPROTECTED = "not_protected"  # "store": the device has no password
BULK_UNSTORED = "not_stored"  # "set" on a protected device: its current password is not stored
BULK_TEXTS = {
    BULK_UNKNOWN: "Protection state unknown – reload device info",
    BULK_UNPROTECTED: "Not password protected",
    BULK_UNSTORED: "Store the current password first",
}
# Refusal of a password for several devices that include a Gen1 device (the text of the dialog's own check)
GEN1_TOO_LONG = "Gen1 devices accept 1–50 characters – choose a shorter password or leave the Gen1 devices out."
# Refusal of "store": Gen2+ always signs in as admin; Gen1 Basic Auth refuses user name and password as one pair
PASSWORD_REJECTED = "The Shelly rejected the password"  # noqa: S105
GEN1_LOGIN_REJECTED = "The Shelly rejected the user name or password"

# Refusals of the device health read before any request: a battery device asleep at the last
# check, and a device that was not reachable at the last check
HEALTH_ASLEEP = "The battery device is asleep – wake it up and check it first"
HEALTH_UNREACHABLE = "The device was not reachable at the last check – check it first"

# Settings returned after a change (the device dialogs show what the device stored)
SETTINGS_ANSWER = (
    "shelly_name", "ntp", "eco", "ap", "ap_config", "ble", "ble_proxy", "ble_active", "cloud", "cloud_connected",
    "debug_ws", "outputs",
)

# Settings that can be changed on multiple devices in one step (set_settings); the access
# point only off (turning it on needs its name and password)
BULK_SETTINGS = ("ntp", "eco", "cloud", "ble", "debug_ws", "ap")
# English names of BULK_SETTINGS for the activity log and the app log
SETTING_LABELS = {
    "ntp": "NTP server",
    "eco": "Eco mode",
    "cloud": "Cloud",
    "ble": "Bluetooth",
    "debug_ws": "Websocket debug log",
    "ap": "Access point",
}
# Settings with a dialog of their own that reads the device first (refresh_settings)
DIALOG_SETTINGS = ("name", "aop", *BULK_SETTINGS)
# Switch and the value read with a request of its own while it is on: the dialog of another
# setting leaves the value out
LEFT_OUT_VALUES = (("cloud", "cloud_connected"), ("ble", "ble_proxy"))
# Why a setting for multiple devices leaves a device out (besides the BLOCK_* codes of edit_blocker,
# and with BLOCK_REMOVED and the HEALTH_BLOCK_* codes of health_blocker, whose texts SETTING_TEXTS includes)
SETTING_UNSUPPORTED = "unsupported"  # the device or its firmware does not have the setting
SETTING_BLE_AUTO = "ble_auto"  # Bluetooth runs automatically (firmware 2.0+): no switch
SETTING_GEN1 = "gen1"  # access point and websocket debug log: not on Gen1 devices
SETTING_UNKNOWN = "unknown_value"  # the current value of the device is not known (not read)
SETTING_TEXTS = {
    BLOCK_REMOVED: "removed from Home Assistant",
    SETTING_UNSUPPORTED: "not supported by this device",
    SETTING_BLE_AUTO: "Bluetooth runs automatically – no switch",
    SETTING_GEN1: "not on Gen 1",
    SETTING_UNKNOWN: "value unknown – reload device info",
    **HEALTH_BLOCK_TEXTS,
}
# Results of a device of set_settings that failed: the error before or while writing (refused, never
# reached, or no answer and the read-back shows another value), a value the device did not apply
# (with the value it reads back), a change that could not be read back
SETTING_FAILED = "{error} – nothing changed"
SETTING_NOT_APPLIED = "The Shelly accepted the request but did not apply it (read back: {value}) – nothing changed"
SETTING_UNVERIFIED = "Sent, but the Shelly could not be read back – check it again"
# Ending of the failure texts above that the log entry of the run leaves out of "detail"
NOTHING_CHANGED = " – nothing changed"
# Refusals of a whole set_settings request: an unknown setting (refresh_settings refuses it
# too), and turning the access point on
UNKNOWN_SETTING = "Unknown setting"
AP_ONLY_OFF = "The access point can only be turned off on multiple devices"
# Most devices of one request for several devices (passwords, settings)
BULK_MAX_DEVICES = 500


class DeviceSettings(Transfers):
    """Device settings and the per-device password."""

    # ---------------------------------------------------------------------------------- Reading the device

    @staticmethod
    def _apply_info(dev: Device, info: dict[str, Any], mac: str | None = None) -> None:
        """Take over the identity read from the device; a changed version (e.g.
        update via the Shelly app) sets last_update. Another Shelly (another MAC address
        than mac, else the stored one, or another generation, see refuse_other) raises
        OtherDeviceError and changes nothing."""
        refuse_other(dev, info.get("gen"), info.get("mac"), mac)
        if dev.get("version") and dev["version"] != info["version"]:
            dev["last_update"] = int(time.time())
        dev.update(**info)

    async def _read_settings(
        self, device_id: str, dev: Device, extended: bool = False, raise_auth: bool = False
    ) -> bool:
        """Read settings and feature states (see shelly.read_settings). True on success.

        A failure must not stop the firmware check: the old values stay, but
        settings_error marks them as unknown (shown as such, logged as warning or
        error) – a failed read-back is never reported as confirmed. Exception
        raise_auth: a missing or refused password (AuthError), a device that requires
        HTTPS (HttpsRequiredError) and a certificate that needs a review
        (CERTIFICATE_ERRORS) are raised after settings_error is set, so the check fails
        as an error of the device. A
        battery state reported by the device replaces one derived from Home
        Assistant (battery_source)."""
        try:
            answer = await shelly.read_settings(
                self.session, dev["gen"], dev["origin"], dev["type"], self._auth(device_id, dev), extended
            )
            dev.update(answer)
            if "battery" in answer:
                dev["battery_source"] = BATTERY_FROM_DEVICE
            self._pin_accepted(dev)
        except (TimeoutError, ShellyError, aiohttp.ClientError, KeyError, ValueError) as err:
            log.warning("%s: reading settings failed: %s", dev.get("name"), err)
            message = error_text(err, 300) or type(err).__name__
            dev["settings_error"] = {"message": message, "severity": severity_of(err)}
            if raise_auth and isinstance(err, (AuthError, HttpsRequiredError, *CERTIFICATE_ERRORS)):
                raise
            return False
        except Exception as err:
            # An answer of an unexpected shape: the values stay unknown as well
            log.exception("%s: unexpected error while reading the settings", dev.get("name"))
            dev["settings_error"] = {"message": unexpected_text(err), "severity": "error"}
            return False
        dev.pop("settings_error", None)
        dev["settings_at"] = int(time.time())
        return True

    def _settings_device(self, device_id: str, local: bool = False, identifies: bool = False) -> Device:
        """Device whose settings may be read/changed now (edit_blocker: reachable; not
        installing, checked – in a full check also while it waits for the Shelly update
        server or downloads its firmware –, reloading, restoring or restarting; no other Shelly
        found at its address, see other_shelly_found). Raises ShellyError with the text of the
        reason otherwise – OtherDeviceError (ANOTHER_SHELLY) for another Shelly, like the check.
        Another Shelly found at its address does not block a caller that sends nothing to the
        device (local: forgetting the stored password) or one that compares the identity at the
        /shelly answer before any credentials are sent (identifies: Reload Device Info)."""
        blocker = self.edit_blocker(device_id)
        if blocker == BLOCK_OTHER_SHELLY and (local or identifies):
            return self.devices[device_id]
        if blocker == BLOCK_OTHER_SHELLY:
            raise OtherDeviceError(ANOTHER_SHELLY)
        if blocker:
            raise ShellyError(BLOCKER_TEXTS[blocker])
        return self.devices[device_id]

    async def _known_device(self, device_id: str, dev: Device) -> None:
        """Compare the Shelly that answers at the address of dev with the known device right
        before an action sends it a signed request (shelly.device_info: its /shelly answer
        needs no credentials). Another Shelly there (another MAC address than the known one –
        of the device registry noted at the last check, else the stored one –, or another
        generation, see refuse_other) raises OtherDeviceError (ANOTHER_SHELLY) at that answer:
        nothing signed is sent to it, the entry stays as it is and no finding is noted (only
        a check notes one, see note_other_shelly). Credentials are looked up only for the
        known device itself, if its /shelly answer lacks a field of the device information."""
        await shelly.device_info(
            self.session, dev["origin"], self._auth_for(device_id), lambda gen, _sid, mac: refuse_other(dev, gen, mac)
        )

    async def refresh_settings(self, device_id: str, setting: object = None) -> dict[str, Any]:
        """Read the current settings directly from the Shelly (before editing); another
        Shelly at its address is refused first (_known_device).

        setting (DIALOG_SETTINGS, else ValueError before any request) names the setting
        whose dialog opens: only what it shows is read (see shelly.read_settings). The
        answer leaves out what was not read; the stored values of it stay, and so does the
        time of the last read (settings_at), so they are not shown as read now. Everything
        is read without setting, while the stored values are not confirmed (their last read
        failed, settings_error, or there was none yet), and when cloud or Bluetooth is on
        in another way than stored: the stored value left out belongs to the old state."""
        if setting is not None and (not isinstance(setting, str) or setting not in DIALOG_SETTINGS):
            raise ValueError(UNKNOWN_SETTING)
        dev = self._settings_device(device_id)
        await self._known_device(device_id, dev)
        if dev.get("settings_error") or not dev.get("settings_at"):
            setting = None
        device = (self.session, dev["gen"], dev["origin"], dev["type"], self._auth(device_id, dev))
        settings = await shelly.read_settings(*device, setting=setting)
        left_out = [(switch, value) for switch, value in LEFT_OUT_VALUES if value not in settings]
        if setting is not None and any(settings.get(switch) != dev.get(switch) for switch, _value in left_out):
            setting = None
            settings = await shelly.read_settings(*device)
        dev.update(settings)
        self._pin_accepted(dev)
        if setting is None or not left_out:
            dev.pop("settings_error", None)
            dev["settings_at"] = int(time.time())
        self.save()
        return settings

    async def read_protection(self, device_id: str) -> dict[str, Any]:
        """Read the password protection live from the Shelly before the password dialog
        opens (/shelly, no authentication): {"protected": True | False | None (not
        reported), "password_set"}, for Gen1 also "username" (the stored user name, else
        "admin"; not secret). The value replaces the one of the last check (the lock
        icon shows it too). An answer of another Shelly at the address is refused
        (ANOTHER_SHELLY): another MAC address (than the one of the device registry noted at
        the last check, else the stored one) or generation (refuse_other), or a Gen2+ ID of
        another device."""
        dev = self._settings_device(device_id)
        state = await shelly.protection_status(self.session, dev["origin"])
        refuse_other(dev, state.gen, state.mac)
        if (dev.get("gen") or 1) >= 2 and not state.same_device(dev.get("shelly_id"), dev.get("mac")):
            raise ShellyError(ANOTHER_SHELLY)
        self._pin_accepted(dev)
        dev["auth_enabled"] = state.enabled
        self.save()
        result: dict[str, Any] = {
            "protected": state.enabled, "password_set": self.credentials.has_device_password(device_id)
        }
        if (dev.get("gen") or 1) == 1:
            result["username"] = self.credentials.username_for(device_id)
        return result

    async def reload_device(self, device_id: str) -> dict[str, str | None]:
        """Reload Device Info: identity, installed firmware and the settings/feature
        states the app shows – read from the device only.

        No offer, changelog or download request and no update detection: known
        update information and its check time stay; only info_refreshed is set.
        If the installed version reached the known offer, the device is shown as
        up to date (derived locally, the offer is not re-checked). Returns
        {"warning": text or None}; raises ShellyError if the device is unavailable.
        Another Shelly at the address (another MAC address than the one of the device
        registry noted at the last check, else the stored one, or another generation, see
        refuse_other) raises OtherDeviceError before any credentials are sent; the entry
        stays as it is. So the reload also runs after a check found another Shelly there
        (BLOCK_OTHER_SHELLY): if the device itself answers again, that finding ends
        (own_shelly_answered: its shown state from before comes back – without a known
        one the device shows no check result until the next check –, a scheduled
        installation can run again) – nothing else does."""
        if self.checking:
            raise ShellyError("Check in progress – please try again afterwards")
        dev = self._settings_device(device_id, identifies=True)
        self.reloading.add(device_id)

        def identified(gen: int, sid: str | None, mac: str) -> None:
            """Compare the /shelly answer with the known device, then take its identity over."""
            refuse_other(dev, gen, mac)
            own_shelly_answered(dev)
            dev.update(gen=gen, shelly_id=sid)
            if mac:
                dev["mac"] = mac

        self.activity[device_id] = ACTIVITY_RELOADING
        try:
            info = await shelly.device_info(self.session, dev["origin"], self._auth_for(device_id), identified)
            self._pin_accepted(dev)
            self._apply_info(dev, info)
            ok = await self._read_settings(device_id, dev, extended=True)
            if dev.get("status") in (STATUS_READY, STATUS_AVAILABLE, STATUS_UNCLEAR) and dev.get("offer_version"):
                try:
                    reached = shelly.parse_version(info["version"]) >= shelly.parse_version(dev["offer_version"])
                except ShellyError:
                    reached = False
                if reached:
                    dev.update(status=STATUS_CURRENT, file=None, sha256=None, message="Known offer installed")
                    for marker in ("install_failed", "store_fallback", "step_target"):
                        dev.pop(marker, None)  # they belong to the offer that is installed now
            dev["info_refreshed"] = int(time.time())
        except (TimeoutError, aiohttp.ClientError, KeyError, ValueError, OSError) as err:
            raise ShellyError(f"Device not reachable: {error_text(err, 200) or type(err).__name__}") from None
        finally:
            self.reloading.discard(device_id)
            self.activity.pop(device_id, None)
            self.cleanup_firmware()
            self.save()
        return {"warning": None if ok else f"Device status not readable: {dev['settings_error']['message']}"}

    # --------------------------------------------------------------------------------- Changing the device

    def set_ignored(self, device_id: str, ignored: object) -> None:
        """Ignore or resume a device. Purely local: nothing is sent to the device and
        no check is started (an ignored device keeps its last known state)."""
        if device_id not in self.devices:
            raise KeyError(device_id)
        if not isinstance(ignored, bool):
            raise ValueError("ignored: true or false expected")
        dev = self.devices[device_id]
        if ignored and dev.get("removed"):
            raise ValueError("A removed device cannot be ignored")
        if ignored:
            dev["ignored"] = True
        else:
            dev.pop("ignored", None)
        self.save()

    def forget_device(self, device_id: str, confirm: object = False, user: str = "unknown") -> None:
        """Remove from list: forget a device that was removed from Home Assistant
        (marker removed) – its stored data (also its certificate pin: the pin registry
        is rebuilt) and stored password. Only with confirm,
        and not while the device is checked, installed, reloaded or its certificate is
        being trusted. A device that
        shows up in the registry again is found anew by the next full check. Logged."""
        if device_id not in self.devices:
            raise KeyError(device_id)
        dev = self.devices[device_id]
        if not dev.get("removed"):
            raise ValueError("Only devices removed from Home Assistant can be removed from the list")
        if confirm is not True:
            raise ValueError("Removal not confirmed")
        busy = device_id in self.installing or dev.get("status") == STATUS_INSTALLING or device_id in self.restoring
        if busy or device_id in self.device_checks or device_id in self.reloading or self.checking:
            raise ShellyError("Device is being checked, installed or restored – please try again afterwards")
        if device_id in self._trusting:
            raise ShellyError(CERT_TRUSTING)
        self._drop_device(device_id, user)
        self.save()

    def _drop_device(self, device_id: str, user: str, reason: str | None = None) -> None:
        """Forget a listed device (forget_device, Checks._drop_never_reached): its stored
        password, its entry and with it its certificate pin (registry rebuilt), and what the
        layers above keep for it (_forgotten_device); the store list is brought up to date.
        Logged; reason: why, when it was not the decision of the user. A password that
        cannot be deleted (write error) raises ShellyError: the device stays listed then.
        The caller has checked that nothing runs on the device, and saves."""
        name = str(self.devices[device_id].get("name") or device_id)
        self.credentials.remove(device_id)
        self.devices.pop(device_id)
        self._rebuild_pins()
        log.info("Removed device %s removed from the list by %s%s", name, user, f" ({reason})" if reason else "")
        self.events.add("device", action="forgotten", device=name, user=user, reason=reason)
        self.cleanup_firmware()
        self._forgotten_device(device_id, name, user)

    def _forgotten_device(self, device_id: str, name: str, user: str) -> None:
        """Hook after a device was dropped from the list (_drop_device; name: its former
        name, user: who dropped it): layers above remove what they keep under its ID."""

    async def change_settings(
        self, device_id: str, changes: dict[str, Any], user: str = "unknown", log_entry: bool = True,
        confirm_lost: bool = False,
    ) -> tuple[dict[str, Any], bool, bool, list[str]]:
        """Validate, send to the Shelly, read back.

        Returns (settings, restart_required, verified, not_applied). verified is False
        if the read-back failed (the change is then unconfirmed); not_applied names the
        settings the device accepted but reports with another value afterwards. Every
        attempt that reaches the device is written to the activity log – as failed if
        a value was not applied. An access point form the Shelly refused raises a
        ShellyError with a readable text that keeps the device's answer (_ap_refusal).
        Another Shelly at the address of the device is refused before the settings are sent
        (_known_device: nothing signed reaches it); that refusal is logged as a failed change
        like any other error of the device.
        From the refusal check (_settings_device) to the end the device counts as busy
        (setting_actions, see device_busy: no check, installation, restart or other change meanwhile);
        released also on an error. Nothing within asks _settings_device or edit_blocker again.
        log_entry False: no entry of its own (the run of a schedule writes one entry for
        all its devices). confirm_lost (the run of set_settings): when the settings were sent
        and only the answer is missing (shelly.answer_missing), they are read back instead of
        raising the error at once. The device holds them: the normal result (restart_required
        False, it did not tell). It cannot be read: verified False. It holds another value: the
        error of the write is raised, now confirmed. The settings are never sent again."""
        dev = self._settings_device(device_id)
        self.setting_actions[device_id] = self.setting_actions.get(device_id, 0) + 1
        try:
            return await self._write_settings(device_id, dev, changes, user, log_entry, confirm_lost)
        finally:
            left = self.setting_actions.pop(device_id, 1) - 1
            if left:
                self.setting_actions[device_id] = left
            elif (ended := self._settings_ended.pop(device_id, None)) is not None:
                ended.set()  # a full check waits for the device (settings_end)

    async def _write_settings(
        self, device_id: str, dev: Device, changes: dict[str, Any], user: str, log_entry: bool,
        confirm_lost: bool,
    ) -> tuple[dict[str, Any], bool, bool, list[str]]:
        """The work of change_settings on the device it checked and marked as busy: validate,
        send, read back, log; the same result and errors."""
        clean = shelly.validate_settings(changes, dev.get("outputs") or [])
        if ("ap" in clean or "ap_config" in clean) and dev.get("gen") == 1:
            raise ValueError(shelly.GEN1_AP_NOTE)
        if "ap_config" in clean:
            if dev.get("ap") == UNSUPPORTED:
                raise ValueError("This device/firmware has no access point switch")
            if "range_extender" in clean["ap_config"] and (dev.get("ap_config") or {}).get("range_extender") is None:
                raise ValueError("This device/firmware has no range extender")
            # "keep" leaves the protection as it is: only for a running access point the
            # device reports with a password (as the form offers it, read just before).
            # Otherwise an access point that is open by default would be turned on open
            # without the accepted risk.
            protected = dev.get("ap") is True and (dev.get("ap_config") or {}).get("open") is False
            if clean["ap_config"].get("security") == "keep" and not protected:
                raise ValueError("Choose a password or an open access point")
        for key, label in (
            ("ap", "an access point switch"),
            ("ble", "a global Bluetooth switch"),
            ("debug_ws", "websocket debug log"),
            ("cloud", "a cloud switch"),
        ):
            # Bluetooth AUTO (firmware 2.0+) has no switch either
            if key in clean and (dev.get(key) == UNSUPPORTED or (key == "ble" and dev.get(key) == AUTO)):
                raise ValueError(f"This device/firmware has no {label}")
        diff = self._settings_diff(dev, clean)
        sending = False  # the settings are on their way: an error may belong to the answer only
        lost: Exception | None = None  # the answer to the settings is missing, the read-back decides
        restart = False
        try:
            await self._known_device(device_id, dev)
            sending = True
            restart = await shelly.write_settings(
                self.session, dev["gen"], dev["origin"], clean, self._auth(device_id, dev)
            )
        except (TimeoutError, ShellyError, aiohttp.ClientError, ValueError) as err:
            if confirm_lost and sending and shelly.answer_missing(err, dev["gen"]):
                lost = err
                log.warning("%s: no answer to the settings (%s) – reading them back", dev.get("name"),
                            error_text(err, 300) or type(err).__name__)
            else:
                readable = self._ap_refusal(err, dev, clean)
                # A readable refusal keeps the device's answer (up to 160 characters): 400 hold it in full
                error = (error_text(readable, 400) if readable else error_text(err, 300)) or type(err).__name__
                if log_entry:
                    self.events.add("setting", ok=False, device=dev.get("name"), changes=diff, user=user, error=error)
                if readable:
                    raise ShellyError(readable) from err
                raise
        if "eco" in clean and lost is None:  # the device may restart and miss the read-back
            dev["eco"] = clean["eco"]
        verified = await self._read_settings(device_id, dev)  # show what the device really stored
        not_applied = self._not_applied(dev, clean) if verified else []
        if not_applied:
            error = "Not applied by the Shelly: " + ", ".join(not_applied)
            log.warning("%s: %s (changed by %s)", dev.get("name"), error, user)
            if log_entry:
                self.events.add("setting", ok=False, device=dev.get("name"), changes=diff, user=user, error=error)
            if lost is not None:
                self.save()
                raise lost
        elif verified or lost is None:
            log.info("%s: settings changed by %s (%s)", dev.get("name"), user, ", ".join(sorted(clean)))
            if log_entry:
                self.events.add("setting", device=dev.get("name"), changes=diff, user=user)
        self.save()
        settings = {k: dev.get(k) for k in SETTINGS_ANSWER}
        return settings, restart, verified, not_applied

    @staticmethod
    def _ap_refusal(err: BaseException, dev: Device, clean: dict[str, Any]) -> str:
        """Readable text of an access point form the Shelly refused (shelly.ap_refusal), or ""
        if err is no such refusal or keeps its text. Only a change of the access point form
        alone is read this way: with other settings in the same request (possible through the
        API only) the refusal may belong to another call, so it keeps its text. Only the
        device's own refusal (shelly.DeviceError of the RPC answer, or a plain ShellyError) is rewritten; a password,
        sign-in or HTTPS error keeps its kind and text. dev is not read again after a failed
        write, so its ap_config is the state read just before the dialog opened: open False
        means the access point had a password."""
        if set(clean) != {"ap_config"} or type(err) not in (ShellyError, shelly.DeviceError):
            return ""
        text = str(err)
        readable = shelly.ap_refusal(
            text, clean["ap_config"].get("security") == "open", (dev.get("ap_config") or {}).get("open") is False
        )
        return readable if readable != text else ""

    @staticmethod
    def _not_applied(dev: Device, clean: dict[str, Any]) -> list[str]:
        """Labels of written settings whose read-back value differs from the written one."""
        labels: list[str] = []
        for key, prop, label in (
            ("name", "shelly_name", "Shelly name"),
            ("ntp", "ntp", "NTP server"),
            ("eco", "eco", "Eco mode"),
            ("ap", "ap", "Access point"),
            ("ble", "ble", "Bluetooth"),
            ("debug_ws", "debug_ws", "Websocket debug log"),
            ("cloud", "cloud", "Cloud"),
        ):
            if key not in clean:
                continue
            wanted, stored = clean[key], dev.get(prop)
            if isinstance(wanted, str):
                stored = stored or ""  # no name reported = empty name
            if stored != wanted:
                labels.append(label)
        labels += DeviceSettings._ap_not_applied(dev, clean.get("ap_config"))
        outputs = {o["key"]: o for o in dev.get("outputs") or []}
        for key, value in clean.get("aop", {}).items():
            output = outputs.get(key, {})
            if output.get("aop") != value:
                name = output.get("name") if output.get("name") not in (None, key) else key
                labels.append(f"Power-on action {clip(name, 64)}")
        return labels

    @staticmethod
    def _ap_not_applied(dev: Device, wanted: dict[str, Any] | None) -> list[str]:
        """Labels of the access point form the read-back does not show (an unknown value,
        None, counts as applied: the device does not report it)."""
        if wanted is None:
            return []
        stored = dev.get("ap_config") or {}
        labels = ["Access point"] if dev.get("ap") != wanted["enable"] else []
        if wanted.get("ssid") and stored.get("ssid") not in (None, wanted["ssid"]):
            labels.append("Access point name")
        is_open = {"password": False, "open": True}.get(wanted.get("security", "keep"))
        if is_open is not None and stored.get("open") not in (None, is_open):
            labels.append("Access point security")
        if "range_extender" in wanted and stored.get("range_extender") not in (None, wanted["range_extender"]):
            labels.append("Range extender")
        return labels

    @staticmethod
    def _ap_diff(dev: Device, wanted: dict[str, Any]) -> list[dict[str, Any]]:
        """Old -> new of the access point form for the log – never the password itself,
        only that one was set."""
        onoff: dict[object, str] = {True: "on", False: "off"}
        stored = dev.get("ap_config") or {}
        diff = [{"setting": "Access point", "old": onoff.get(dev.get("ap")), "new": onoff[wanted["enable"]]}]
        if "ssid" in wanted and wanted["ssid"] != stored.get("ssid"):
            diff.append({"setting": "Access point name", "old": stored.get("ssid") or "default",
                         "new": wanted["ssid"] or "default"})
        security = wanted.get("security", "keep")
        if security != "keep":
            old = "open" if stored.get("open") is True else "password" if stored.get("open") is False else None
            diff.append({"setting": "Access point security", "old": old,
                         "new": "open" if security == "open" else "new password"})
        if "range_extender" in wanted:
            diff.append({"setting": "Range extender", "old": onoff.get(stored.get("range_extender")),
                         "new": onoff[wanted["range_extender"]]})
        return diff

    @staticmethod
    def _settings_diff(dev: Device, clean: dict[str, Any]) -> list[dict[str, Any]]:
        """Old -> new values of a settings change, readable for the log; a value the
        change leaves as it is (e.g. "Access point: on -> on") gets no line."""
        onoff: dict[object, str] = {True: "on", False: "off"}
        diff: list[dict[str, Any]] = []
        if "name" in clean:
            diff.append({"setting": "Shelly name", "old": dev.get("shelly_name"), "new": clean["name"]})
        if "ntp" in clean:
            diff.append({"setting": "NTP server", "old": dev.get("ntp"), "new": clean["ntp"]})
        for key, label in (
            ("eco", "Eco mode"),
            ("ap", "Access point"),
            ("ble", "Bluetooth"),
            ("debug_ws", "Websocket debug log"),
            ("cloud", "Cloud"),
        ):
            if key in clean:
                diff.append({"setting": label, "old": onoff.get(dev.get(key)), "new": onoff[clean[key]]})
        if "ap_config" in clean:
            diff += DeviceSettings._ap_diff(dev, clean["ap_config"])
        outputs = {o["key"]: o for o in dev.get("outputs") or []}
        for key, value in clean.get("aop", {}).items():
            old = outputs.get(key, {})
            label = old.get("name") if old.get("name") not in (None, key) else key
            diff.append(
                {"setting": f"Power-on action {clip(label, 64)}", "old": old.get("aop"), "new": value}
            )
        return [line for line in diff if line["old"] != line["new"]]

    async def wifi_signal(self, device_id: str) -> dict[str, int | None]:
        """Wi-Fi signal of the device in dBm, read now for the installation dialog
        (same restrictions as reading the settings; not stored, not logged):
        {"rssi": dBm or None} – None for a device that is not on Wi-Fi (cable); a value
        that cannot be read raises ShellyError (the dialog shows "unknown"). Another Shelly
        at the address of the device is refused first (_known_device)."""
        dev = self._settings_device(device_id)
        try:
            await self._known_device(device_id, dev)
            rssi = await shelly.wifi_signal(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        except (TimeoutError, aiohttp.ClientError, KeyError, ValueError, OSError) as err:
            raise ShellyError(f"Device not reachable: {error_text(err, 200) or type(err).__name__}") from None
        return {"rssi": rssi}

    async def device_health(self, device_id: str) -> dict[str, dict[str, Any]]:
        """Health of the device, read now in one request (status dialog; same restrictions as
        reading the settings; not stored, not logged): {"health": {...}} with only the values
        the device reports (shelly.device_health: rssi, uptime, temperature, overtemp,
        battery). A battery device asleep at the last check (status STATUS_ASLEEP) and a
        device that was not reachable at the last check (unreachable) are refused before any
        request (HEALTH_ASLEEP, HEALTH_UNREACHABLE). Another Shelly at the address of the
        device is refused first (_known_device)."""
        dev = self._settings_device(device_id)
        if dev.get("status") == STATUS_ASLEEP:
            raise ShellyError(HEALTH_ASLEEP)
        if dev.get("unreachable") is True:
            raise ShellyError(HEALTH_UNREACHABLE)
        try:
            await self._known_device(device_id, dev)
            health = await shelly.device_health(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        except (TimeoutError, aiohttp.ClientError, KeyError, ValueError, OSError) as err:
            raise ShellyError(f"Device not reachable: {error_text(err, 200) or type(err).__name__}") from None
        return {"health": health}

    async def restart_device(self, device_id: str, identified: bool = False) -> None:
        """Restart the Shelly (same restrictions as changing settings). Not logged. Another
        Shelly at the address of the device is refused before the command (_known_device);
        identified: the caller compared the device right before (a schedule restarts the
        device just after changing its settings), so its /shelly answer is not read again."""
        dev = self._settings_device(device_id)
        if not identified:
            await self._known_device(device_id, dev)
        await shelly.restart(self.session, dev["gen"], dev["origin"], self._auth(device_id, dev))
        log.info("%s: restart requested", dev.get("name"))

    # ------------------------------------------------------------------------------------- Device password

    async def set_device_password(
        self,
        device_id: str,
        mode: str,
        password: str | None = None,
        confirm: object = False,
        acknowledged: object = False,
        user: str | None = None,
        keep: object = True,
        *,
        username: object = None,
    ) -> dict[str, Any]:
        """Password dialog. Modes:

        - store:  the device is protected; test the entered password, then store it
        - enable: the device is unprotected; set a new password on the device
        - change: the device is protected and its password is stored; set a new one
        - remove: the device is protected and its password is stored; disable it
        - forget: delete the locally stored password only (the device is untouched)

        Every mode needs confirm=True, enable/change also acknowledged=True (the
        user stored the new password). keep=False (enable/change only): the new
        password is verified on the device but not stored in this app – a stored
        password is deleted once the device confirms the new one. The protection status is read live from
        the device (/shelly) – stored credentials never count as protection.
        Device writes are verified afterwards; local credentials change only after
        a verified success, so an ambiguous answer never loses the recovery
        credential. Exception: a Gen2+ Shelly.SetAuth refused at sign-in (wrong stored
        password, or the device blocks sign-ins) was not executed and is not verified –
        each further signed request would count as one more failed attempt on the
        device. Results are logged – never the password or hash. A password longer than
        the generation accepts (Gen1: 50 characters) is refused before the device is
        contacted, and so is every mode that stores or needs a stored password while the
        stored passwords are not available (Credentials.refusal); only "forget" and
        enable/change without storing are left then. A confirmed new password whose file
        cannot be written is kept in memory until the app restarts.

        user is the Home Assistant user (log). username is the Gen1 user name for
        store/enable (None: "admin"); change keeps the stored user name, remove and
        forget do not use it. A Gen2+ device refuses any user name other than "admin"
        (ValueError), as does an invalid name (validate_username), both before the
        device is contacted."""
        if mode not in PASSWORD_MODES:
            raise ValueError("Unknown password action")
        if confirm is not True:
            raise ValueError("Confirmation required")
        if mode in ("enable", "change") and acknowledged is not True:
            raise ValueError("Confirm that the new password is stored securely")
        if not isinstance(keep, bool) or (not keep and mode not in ("enable", "change")):
            raise ValueError("Invalid storage choice")
        dev = self._settings_device(device_id, local=mode == "forget")
        name = dev.get("name")
        if username is not None:
            validate_username(username)
            if (dev.get("gen") or 1) >= 2 and username != shelly.AUTH_USER:
                raise ValueError(GEN2_FIXED_USER)
        if mode == "forget":
            if self.credentials.has_device_password(device_id):
                self.credentials.remove(device_id)
                log.info("%s: stored device password deleted by %s", name, user)
                self.events.add("password", device=name, action="forgotten", user=user)
            return {"protected": dev.get("auth_enabled")}
        refusal = self.credentials.refusal
        if refusal is not None and (keep or mode in ("change", "remove")):
            # The stored passwords cannot be read or changed in this run: refused before the
            # device is contacted, so the device never gets a password the app cannot keep
            raise ShellyError(refusal)
        gen, origin, realm = dev["gen"], dev["origin"], dev.get("shelly_id")
        if mode in ("store", "enable", "change"):
            validate_password(password, max_password(gen))  # refused before the device is contacted
        # A full check leaves the device listed meanwhile (second registry entry)
        self.password_actions[device_id] = self.password_actions.get(device_id, 0) + 1
        try:
            result = await self._password_action(
                device_id, dev, mode, password, gen, origin, realm, keep, username=username
            )
        except (TimeoutError, ShellyError, aiohttp.ClientError, ValueError) as err:
            error = error_text(err, 300) or type(err).__name__
            if not isinstance(err, ValueError):  # input errors never reached the device
                self.events.add("password", ok=False, device=name, action=mode, user=user, error=error)
            raise
        finally:
            left = self.password_actions.pop(device_id, 1) - 1
            if left:
                self.password_actions[device_id] = left
            self.save()
        action = {"store": "stored", "enable": "enabled", "change": "changed", "remove": "removed"}[mode]
        if keep:
            log.info("%s: password %s by %s", name, action, user)
            self.events.add("password", device=name, action=action, user=user)
        else:
            log.info("%s: password %s by %s, not stored in this app", name, action, user)
            self.events.add("password", device=name, action=action, user=user, stored=False)
        return result

    def bulk_step(self, device_id: str, mode: str) -> tuple[str | None, str | None]:
        """What a multi-device password action (BULK_MODES) does on one device:
        (single-device mode, None) or (None, code why it is skipped: a BLOCK_* code of
        edit_blocker, or a BULK_* code). "set" enables the protection of an unprotected
        device and changes the password of a protected one whose current password is
        stored (the app needs it to change). The state of every device carries it for
        both modes (bulk_steps); the run checks it again per device."""
        blocker = self.edit_blocker(device_id)
        if blocker:
            return None, blocker
        protected = self.devices[device_id].get("auth_enabled")
        if protected is None:
            return None, BULK_UNKNOWN
        if mode == "store":
            return ("store", None) if protected else (None, BULK_UNPROTECTED)
        if not protected:
            return "enable", None
        if not self.credentials.has_device_password(device_id):
            return None, BULK_UNSTORED
        return "change", None

    def bulk_steps(self, device_id: str) -> dict[str, dict[str, str | None]]:
        """bulk_step of the device for every mode: {mode: {"action", "blocker"}}."""
        steps = {mode: self.bulk_step(device_id, mode) for mode in BULK_MODES}
        return {mode: {"action": action, "blocker": code} for mode, (action, code) in steps.items()}

    def bulk_password_step(self, device_id: str, mode: str) -> tuple[str | None, str]:
        """bulk_step with the reason as text: (single-device mode, "") or (None, why the
        device is skipped)."""
        if device_id not in self.devices:
            return None, "Unknown device"
        action, code = self.bulk_step(device_id, mode)
        return (action, "") if action else (None, BULK_TEXTS.get(code or "", BLOCKER_TEXTS.get(code or "", "")))

    async def set_passwords(
        self,
        mode: str,
        device_ids: object,
        password: str | None,
        confirm: object = False,
        acknowledged: object = False,
        user: str | None = None,
        keep: object = True,
        *,
        username: object = None,
    ) -> list[dict[str, Any]]:
        """Password action for several devices in one step – each device is set,
        verified, stored and logged on its own exactly like the single-device dialog
        (set_device_password). Runs in parallel up to the option
        max_parallel_installs; a failure on one device does not stop the others,
        devices the action does not fit or that are busy are skipped.
        Returns one result per device: {"id", "name", "result": ok|error|skipped,
        "action", "message"}. A password longer than 50 characters is refused as a whole
        while a chosen device is Gen1 (as the dialog checks it). username (optional,
        checked once up front) is the user name for the Gen1 devices that get a password
        enabled or stored; Gen1 devices whose password is changed keep their stored user
        name, Gen2+ devices always use "admin". While the stored passwords are not
        available (Credentials.refusal) an action that stores the password is refused as a
        whole before any device is contacted."""
        if mode not in BULK_MODES:
            raise ValueError("Unknown password action")
        if confirm is not True:
            raise ValueError("Confirmation required")
        if mode == "set" and acknowledged is not True:
            raise ValueError("Confirm that the new password is stored securely")
        if not isinstance(keep, bool) or (not keep and mode != "set"):
            raise ValueError("Invalid storage choice")
        if not isinstance(password, str) or not password:
            raise ValueError("No password entered")
        if not isinstance(device_ids, list) or not device_ids or len(device_ids) > BULK_MAX_DEVICES:
            raise ValueError("Choose at least one device")
        if not all(isinstance(i, str) and i in self.devices for i in device_ids):
            raise ValueError("Unknown device in the selection")
        ids = list(dict.fromkeys(device_ids))
        if len(password) > MAX_GEN1_PASSWORD and any(self.devices[i].get("gen") == 1 for i in ids):
            raise ValueError(GEN1_TOO_LONG)
        if username is not None:
            validate_username(username)
        refusal = self.credentials.refusal
        if refusal is not None and keep:
            # The stored passwords cannot be read or changed in this run: no device is contacted
            raise ShellyError(refusal)
        slots = asyncio.Semaphore(int(self.options.get("max_parallel_installs", 5)))

        async def one(device_id: str) -> dict[str, Any]:
            """Run the action on one device (skipped if it does not fit or is busy)."""
            name = self.devices[device_id].get("name") or "?"
            async with slots:
                single, reason = self.bulk_password_step(device_id, mode)
                if single is None:
                    return {"id": device_id, "name": name, "result": "skipped", "action": None, "message": reason}
                gen1 = (self.devices[device_id].get("gen") or 1) == 1
                try:
                    await self.set_device_password(
                        device_id, single, password, confirm=True, acknowledged=single != "store" or None,
                        user=user, keep=keep if single != "store" else True,
                        username=username if gen1 and single != "change" else None,
                    )
                except (TimeoutError, ShellyError, aiohttp.ClientError, ValueError, KeyError) as err:
                    message = error_text(err, 300) or type(err).__name__
                    return {"id": device_id, "name": name, "result": "error", "action": single, "message": message}
                except Exception as err:
                    # An error no code path expects stays the result of this device
                    log.exception("%s: unexpected error while setting the password", name)
                    message = unexpected_text(err)
                    return {"id": device_id, "name": name, "result": "error", "action": single, "message": message}
                return {"id": device_id, "name": name, "result": "ok", "action": single, "message": ""}

        results = await asyncio.gather(*(one(i) for i in ids))
        summary = {k: sum(1 for r in results if r["result"] == k) for k in ("ok", "error", "skipped")}
        log.info("Passwords (%s) on %d devices by %s: %s", mode, len(ids), user, summary)
        return list(results)

    # ---------------------------------------------------------------------------------- One setting, several devices

    def setting_step(self, device_id: str, setting: str) -> str | None:
        """Why the setting (BULK_SETTINGS) cannot be changed on the device in a run for
        multiple devices: BLOCK_REMOVED (removed from Home Assistant: such a device is changed
        only in its own dialog), a BLOCK_* code of edit_blocker, SETTING_GEN1 (access point and
        websocket debug log on a Gen1 device), SETTING_UNSUPPORTED (the device reports no
        such setting), SETTING_BLE_AUTO (Bluetooth runs automatically: no switch), a
        HEALTH_BLOCK_* code of health_blocker (asleep, not reachable or an error of the device itself at the last
        check: no request goes to it) or SETTING_UNKNOWN (the current value was not read; an
        NTP server without a value after a successful read of the settings, settings_at, is
        empty and fits) – checked in this order. None:
        possible. The state of every device carries it for every setting (setting_steps);
        the run checks it again per device."""
        if self.devices.get(device_id, {}).get("removed"):
            return BLOCK_REMOVED
        blocker = self.edit_blocker(device_id)
        if blocker:
            return blocker
        dev = self.devices[device_id]
        if setting in ("ap", "debug_ws") and dev.get("gen") == 1:
            return SETTING_GEN1
        value = dev.get(setting)
        if value == UNSUPPORTED:
            return SETTING_UNSUPPORTED
        if setting == "ble" and value == AUTO:
            return SETTING_BLE_AUTO
        health = self.health_blocker(device_id)
        if health:
            return health
        if value is None and not (setting == "ntp" and dev.get("settings_at")):
            return SETTING_UNKNOWN
        return None

    def setting_steps(self, device_id: str) -> dict[str, str | None]:
        """setting_step of the device for every setting of BULK_SETTINGS: {setting: code or None}."""
        return {setting: self.setting_step(device_id, setting) for setting in BULK_SETTINGS}

    @staticmethod
    def _setting_value(value: object) -> str | None:
        """A value of a setting as the log and the results show it: "on"/"off" for a switch,
        the text (at most 64 characters, e.g. an NTP server) or None if it is not known."""
        if isinstance(value, bool):
            return "on" if value else "off"
        return clip(value, 64) if isinstance(value, str) and value else None

    async def set_settings(
        self,
        setting: object,
        value: object,
        device_ids: object,
        confirm: object = False,
        user: str | None = None,
    ) -> list[dict[str, Any]]:
        """One setting (BULK_SETTINGS) for multiple devices in one step: each device is set
        and read back on its own like in its settings dialog (change_settings), in parallel
        up to the option max_parallel_installs; a failure on one device does not stop the
        others, devices the setting does not fit or that are busy are skipped (setting_step,
        checked again at each device's turn). A device that already has the value is written
        again. No device is restarted. The request is refused as a whole (ValueError) for an
        unknown setting, without confirm, for turning the access point on, an invalid value
        (shelly.validate_settings) or a selection that is empty, too long or names an unknown
        device; duplicates are dropped.
        Returns one result per device: {"id", "name", "result": ok|error|skipped, "message"
        ("" if ok), "restart_required" (True only if ok and the device asked for it)}. The run
        writes one entry of the kind "setting" (event "run") with a finding per device."""
        if not isinstance(setting, str) or setting not in BULK_SETTINGS:
            raise ValueError(UNKNOWN_SETTING)
        if confirm is not True:
            raise ValueError("Confirmation required")
        if setting == "ap" and value is not False:
            raise ValueError(AP_ONLY_OFF)
        target = shelly.validate_settings({setting: value}, [])[setting]
        if not isinstance(device_ids, list) or not device_ids or len(device_ids) > BULK_MAX_DEVICES:
            raise ValueError("Choose at least one device")
        if not all(isinstance(i, str) and i in self.devices for i in device_ids):
            raise ValueError("Unknown device in the selection")
        ids = list(dict.fromkeys(device_ids))
        new = self._setting_value(target) or ""
        slots = asyncio.Semaphore(int(self.options.get("max_parallel_installs", 5)))
        findings: list[dict[str, Any]] = []

        async def one(device_id: str) -> dict[str, Any]:
            """Change the setting on one device (skipped if it does not fit or is busy); adds
            its finding for the log entry of the run."""
            dev = self.devices[device_id]
            name = str(dev.get("name") or "?")
            async with slots:
                old = self._setting_value(dev.get(setting))
                result, message, detail, restart = await self._setting_on(device_id, setting, target, user)
            findings.append({
                "device": name, "result": result, "old": old, "new": new,
                "restart_required": True if restart else None, "detail": detail,
            })
            return {"id": device_id, "name": name, "result": result, "message": message, "restart_required": restart}

        results = list(await asyncio.gather(*(one(i) for i in ids)))
        findings.sort(key=lambda f: (str(f["device"]).casefold(), str(f["device"])))
        changed, failed, skipped = (sum(1 for r in results if r["result"] == k) for k in ("ok", "error", "skipped"))
        text = f"{changed} changed"
        if failed:
            text += f" · {failed} failed"
        if skipped:
            text += f" · {skipped} skipped"
        severity = "success" if not failed and not skipped else "error" if not changed and failed else "warning"
        label = SETTING_LABELS[setting]
        log.info("Setting %s → %s on %d devices by %s: %s", label, new, len(ids), user, text)
        self.events.add(
            "setting", severity=severity, event="run", setting=label, value=new, devices=len(ids),
            changed=changed, failed=failed, skipped=skipped, result=text, findings=findings, user=user,
        )
        return results

    async def _setting_on(
        self, device_id: str, setting: str, target: object, user: str | None
    ) -> tuple[str, str, str | None, bool]:
        """Change the setting on one device of set_settings without a log entry of its own.
        Returns (result ok|error|skipped, message for the UI, detail for the log entry of the
        run – the message without its ending NOTHING_CHANGED, None if ok –, restart required).
        A write whose answer is missing is read back first (change_settings, confirm_lost):
        "nothing changed" is only said when the device refused the setting, was never reached
        or shows another value."""
        code = self.setting_step(device_id, setting)
        if code:
            reason = SETTING_TEXTS.get(code) or BLOCKER_TEXTS.get(code, code)
            return "skipped", reason, reason, False
        name = self.devices[device_id].get("name")
        try:
            _settings, restart, verified, not_applied = await self.change_settings(
                device_id, {setting: target}, user=user or "unknown", log_entry=False, confirm_lost=True
            )
        except (TimeoutError, ShellyError, aiohttp.ClientError, ValueError, KeyError) as err:
            error = error_text(err, 300) or type(err).__name__
            log.warning("%s: %s not changed: %s", name, SETTING_LABELS[setting], error)
            return "error", SETTING_FAILED.format(error=error), error, False
        except Exception as err:
            # An error no code path expects stays the result of this device
            log.exception("%s: unexpected error while changing %s", name, SETTING_LABELS[setting])
            message = unexpected_text(err)
            return "error", message, message, False
        if not verified:
            return "error", SETTING_UNVERIFIED, SETTING_UNVERIFIED, False
        if not_applied:
            stored = self._setting_value(self.devices[device_id].get(setting)) or "unknown"
            message = SETTING_NOT_APPLIED.format(value=stored)
            return "error", message, message.removesuffix(NOTHING_CHANGED), False
        return "ok", "", None, bool(restart)

    async def _password_action(
        self,
        device_id: str,
        dev: Device,
        mode: str,
        password: str | None,
        gen: int,
        origin: str,
        realm: str | None,
        keep: bool = True,
        *,
        username: object = None,
    ) -> dict[str, Any]:
        """Device part of set_device_password (see there); raises on any failure.

        Gen1 user name: store and enable use username (None: "admin"), change keeps
        the user name of the stored password, so verification and storing use it too.

        Gen2+: the device ID of the live /shelly answer replaces the known one (as a
        check does) and is the realm sent to Shelly.SetAuth – a known ID from before a
        firmware update could be outdated. It is taken only from the same device
        (shelly.Protection.same_device: the same MAC suffix as the known ID or MAC);
        another Shelly at the address leaves the known ID, which that Shelly is
        expected to refuse. "store" tests the password against the realm the device's
        current password is bound to (shelly.Protection.realm); after the 2.2.0 ID
        change of the 1PM Mini Gen3/Gen4 that is the former ID, the result then
        carries realm_outdated=True and a log line says to change the password once,
        which binds it to the device ID again. If the device does not accept the
        password under that realm, "store" tests it once more under the device ID. A
        stored HA1 answers only a challenge of its own realm (DeviceAuth), so at most
        one of both tests signs a request. Nothing is changed on the device by
        "store".

        Another Shelly at the address (another MAC address than the one of the device
        registry noted at the last check, else the stored one, or another generation, see
        refuse_other) is refused first (OtherDeviceError): no
        password, stored or typed, is sent to it and nothing is stored."""
        state = await shelly.protection_status(self.session, origin)
        refuse_other(dev, state.gen, state.mac)
        self._pin_accepted(dev)
        protected = state.enabled
        dev["auth_enabled"] = protected
        live = gen >= 2 and state.device_id is not None and state.same_device(realm, dev.get("mac"))
        if live:
            dev["shelly_id"] = realm = state.device_id  # an empty ID never replaces a known one
        current = self._auth(device_id, dev)
        candidate = None
        if mode in ("store", "enable", "change"):
            tested = (state.realm or realm) if mode == "store" and live else realm
            if mode == "change":
                username = current.user if current is not None and gen == 1 else None
            candidate = self.credentials.candidate(gen, tested, password, username)
        if mode == "store" and candidate is not None:
            if protected is False:
                raise ShellyError("The device is not password protected – use 'Enable password protection' instead")
            works = await self._auth_works(dev, candidate)
            if not works and gen >= 2 and realm and candidate.realm != realm:
                # The device may challenge with its device ID after all. Only the
                # candidate of the challenge realm signs; the other one is refused
                # locally (DeviceAuth), so this sends no second signed attempt
                candidate = self.credentials.candidate(gen, realm, password, username)
                works = await self._auth_works(dev, candidate)
            if not works:
                raise AuthError(GEN1_LOGIN_REJECTED if gen == 1 else PASSWORD_REJECTED)
            self.credentials.store(device_id, candidate)
            if gen >= 2 and candidate.realm != realm:
                log.info(
                    "%s: stored password is bound to the former device ID of the Shelly – change it once to fix this",
                    dev.get("name"),
                )
                return {"protected": protected, "realm_outdated": True}
            return {"protected": protected}
        if mode == "enable" and protected is not False:
            raise ShellyError(
                "The device is already password protected – store or change its password"
                if protected
                else "The device does not report its protection status"
            )
        if mode in ("change", "remove"):
            if protected is not True:
                raise ShellyError("The device is not password protected")
            if current is None:
                raise ShellyError("Store the current device password first")
        new = None if mode == "remove" else candidate
        try:
            await shelly.set_protection(self.session, gen, origin, realm, new, current)
            answer: BaseException | None = None
        except AuthError as err:
            # Gen2+: Shelly.SetAuth refused at sign-in (401) or blocked (429) was not
            # executed. Nothing is verified then: each further signed read would count
            # as one more failed attempt towards the device's sign-in block. Gen1 keeps
            # the verification of an ambiguous /settings/login answer.
            if gen < 2:
                answer = err
            elif isinstance(err, AuthBlockedError) or current is None:
                raise
            else:
                raise AuthError("The Shelly rejected the stored current password – nothing was changed") from None
        except (TimeoutError, ShellyError, aiohttp.ClientError) as err:
            answer = err  # the change may still have been applied: verify below
        # Verification against the device itself: a new password counts only once it
        # answers the device's challenge, whose realm DeviceAuth compares with its own
        try:
            protected = (await shelly.protection_status(self.session, origin)).enabled
        except (TimeoutError, ShellyError, aiohttp.ClientError):
            protected = None
        dev["auth_enabled"] = protected
        if mode == "remove":
            if protected is False:
                self.credentials.remove(device_id)
                return {"protected": False}
            raise ShellyError(self._unverified("Password protection was not confirmed as removed", answer))
        try:
            confirmed = protected is True and new is not None and await self._auth_works(dev, new)
            if not confirmed and mode == "change" and await self._auth_works(dev, current):
                raise ShellyError(
                    self._unverified("The password was not changed – the previous password still works", answer)
                )
        except AuthBlockedError as err:
            # A blocked device answers no further sign-in: the stored password stays
            raise ShellyError(
                self._unverified(
                    "The new password could not be confirmed – the previously stored password was kept", err
                )
            ) from None
        if confirmed and new is not None:
            # Replaces (or, if not kept, deletes) the old credential only now
            try:
                if keep:
                    self.credentials.store(device_id, new, applied=True)
                else:
                    self.credentials.remove(device_id, applied=True)
            except ShellyError as err:
                # The device has the new password, only the file could not be written: the
                # change is kept in memory (applied=True) and used until the app restarts
                raise ShellyError(
                    f"The device confirmed the new password, but this app could not save the change: {err}. "
                    "It applies only until the app restarts – solve the storage problem, then check the "
                    "stored password of this device"
                ) from None
            return {"protected": True}
        raise ShellyError(
            self._unverified(
                "The new password could not be confirmed – the previously stored password was kept", answer
            )
        )

    async def _auth_works(self, dev: Device, auth: DeviceAuth | None) -> bool:
        """True if an authenticated read succeeds with auth. Only meaningful while
        the device is protected – an unprotected device accepts anything. A sign-in
        block (AuthBlockedError) is raised: it says nothing about the password."""
        try:
            await shelly.read_settings(self.session, dev["gen"], dev["origin"], dev.get("type"), auth)
        except AuthBlockedError:
            raise
        except (TimeoutError, ShellyError, aiohttp.ClientError):  # AuthError included
            return False
        return True

    @staticmethod
    def _unverified(text: str, answer: BaseException | None) -> str:
        """Message for an unconfirmed password change, with the device's answer."""
        return f"{text} ({clip(answer, 120)})" if answer else text
