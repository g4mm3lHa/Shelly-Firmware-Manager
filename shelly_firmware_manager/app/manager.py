"""Manager, layer 9 of 9: the complete object and its view for the UI.

See manager_core for the layers. Everything outside the manager modules uses this
class only.
"""

import logging
import platform
import time
from typing import Any

import diagnostics
import schedule
import shelly_net
from backup_store import normalize_mac
from manager_core import (
    ACTIVITY_RESTARTING,
    BATTERY_FROM_DEVICE,
    DOWNLOAD_BASE_MESSAGES,
    Device,
    can_retry,
    cert_state,
    cert_view,
    has_update,
    installed_recently,
    is_https,
    shown_status,
    valid_https_on,
    valid_served,
)
from manager_schedules import Schedules

log = logging.getLogger("sfm.manager")


def web_url(dev: Device) -> str | None:
    """Link to the web interface of the device, made from its validated origin:
    'http://<ip>:<port>/', or 'https://<ip>/' for a device reached over HTTPS (port 443)."""
    origin = dev.get("origin")
    if not origin:
        return None
    if is_https(origin):
        ip = shelly_net.origin_ip(str(origin)) or ""
        return f"https://[{ip}]/" if ":" in ip else f"https://{ip}/"
    return f"{origin}/"


class Manager(Schedules):
    """Holds the state of all Shellys and controls checks, storage and installation."""

    def public_state(self) -> dict[str, Any]:
        """Only fields the UI needs: no credentials, builds or download diagnosis.

        The device's private IP address and its web interface URL are included on
        purpose (IP column, link to the device); both come from the validated origin.
        Per device "section" names the part of the device list it belongs to
        (manager_core.section_of); "cert" the certificate of a device reached over HTTPS
        (manager_core.cert_view, None for http; never the raw stored fields); "others" is
        the read-only list of Shellys the app cannot update (see
        manager_checks.other_shellys)."""
        fields = (
            "name",
            "shelly_name",
            "gen",
            "type",
            "model",
            "version",
            "offer_version",
            "status",
            "message",
            "sha256",
            "size",
            "last_check",
            "last_success",
            "last_update",
            "ntp",
            "eco",
            "ap",
            "ble",
            "debug_ws",
            "actions",
            "schedules",
            "auth_enabled",
            "battery",
            "outputs",
            "source_url",
            "offer_source",
            "updated",
            "install_failed",
            "store_fallback",
            "step_target",
            "info_refreshed",
            "settings_error",
            "settings_at",  # time the settings were last read from the device (tooltips of the action icons)
            "error_level",
            "ota_progress",
            "ota_phase",
            "downgrade",
            "host_name",
            "address_issue",
            "removed_reachable",
            "cloud",
            "cloud_connected",
            "ble_proxy",
            "ble_active",
            "hold",
            "offer_date",
            "beta",
            "area",
            "unreachable",
            "after_update",
        )
        devices: list[dict[str, Any]] = []
        kept = self._stored_versions()
        stored = self._downgrade_candidates(kept)
        backups = self.backup_counts()
        for key, dev in self.devices.items():
            origin = dev.get("origin")  # checked by resolve_device_origin: private IP, not of Home Assistant
            devices.append(
                {
                    "id": key,
                    **{f: dev.get(f) for f in fields},
                    # Number of stored older versions (row menu: Downgrade enabled or not)
                    "downgrades": self._downgrade_count(dev, stored),
                    # Gen2+: is the installed version stored (way back after the next update)?
                    "way_back": self.way_back(dev, kept),
                    "installing": key in self.installing,
                    # Running step of the installation (status pill and its tooltip) or None
                    "install_step": self.install_step_view(key),
                    # A restart from the app wins over the waiting of a full check
                    "activity": ACTIVITY_RESTARTING if key in self.restarting else self.activity.get(key),
                    "ignored": bool(dev.get("ignored")),
                    # Removed from Home Assistant: since when (seconds) or None
                    "removed": dev.get("removed") or None,
                    # Where the battery marker comes from: "device" or "home_assistant"
                    "battery_source": dev.get("battery_source") or BATTERY_FROM_DEVICE if dev.get("battery") else None,
                    # Shown section: a device in the updates, recently updated or beta card stays while checked
                    "section": self.shown_section(key),
                    # The rules of the device list, decided here (the UI shows them, codes: BLOCK_*):
                    # shown status, offered update, kept installation, retry of a failed one
                    "status_shown": shown_status(dev, key in self.installing),
                    "has_update": has_update(dev),
                    "installed_recently": installed_recently(dev),
                    "retry": can_retry(dev),
                    # why Install, the settings (icons, dialogs, restart, password), the device's own
                    # work in the row menu and a downgrade are not possible now (None: possible)
                    "install_blocker": self.install_blocker(key),
                    "edit_blocker": self.edit_blocker(key),
                    "menu_blocker": self.menu_blocker(key),
                    "downgrade_blocker": self.downgrade_block(key),
                    # why "Install at" is not possible for the device besides install_blocker (None: possible)
                    "plan_blocker": self.plan_block(key),
                    # why "Try again" in the device details is not possible now (work on the device)
                    "probe_blocker": self.device_busy(key),
                    # password action for several devices: {mode: {"action", "blocker"}}
                    "bulk_step": self.bulk_steps(key),
                    # one setting for multiple devices: why each setting cannot be changed now
                    # ({setting: code or None}; the current values are the device fields themselves)
                    "setting_blocker": self.setting_steps(key),
                    # why a run for multiple devices (one setting, HTTPS certificates) sends no request
                    # to the device after its last check (asleep, unreachable, device_error; None: none)
                    "health_blocker": self.health_blocker(key),
                    # Running downgrade: its target version (the offer of the last check stays offer_version)
                    "target": dev.get("pending_version") if dev.get("downgrade") else None,
                    "password_set": self.credentials.has_device_password(key),  # flag only
                    "ip": shelly_net.origin_ip(origin) if origin else None,
                    "web_url": web_url(dev),
                    # Certificate of a device reached over HTTPS: state, pin (with its origin and issuer)
                    # and the one presented last
                    "cert": cert_view(dev),
                    # HTTPS on at the Shelly while the app reaches it over http (port 443 completed a
                    # TLS handshake at the last check that could tell, see Checks._probe_https_on)
                    "https_unused": not is_https(origin) and valid_https_on(dev.get("https_on")),
                    # HTTPS certificate made by this app: what the device details offer ("setup",
                    # "manage" or None) and why it cannot start now (None: possible)
                    "cert_offer": self.cert_offer(key),
                    "cert_blocker": self.cert_blocker(key),
                    # Last complete download of this device's file during its installation (seconds)
                    # while it was made with the current download base URL, else None
                    "served_ok": self.current_download(dev.get("served_ok")),
                    "planned": self.planned_view(dev),  # scheduled installation ("Install at")
                    # Stored backups of the settings: {"count", "kept", "last", "reason", "size"} or None
                    "backups": backups.get(normalize_mac(dev.get("mac")) or ""),
                    # device backup (native) possible: True, False (app backup only) or None (unknown)
                    "native_backup": self.native_support(dev),
                    # Default configuration of the device (status and support, never its password) and
                    # why it cannot be set or removed now (None: possible)
                    "default_config": self.default_config_view(key, dev),
                    "default_config_blocker": self.default_config_blocker(key),
                }
            )
        return {
            "start_id": self.start_id,  # changes with every app start (Settings tab: restart done)
            "devices": devices,
            "others": self.others,
            # Shellys Home Assistant knows but the app does not list (with the reason)
            "listing": self.listing,
            "offer_after_days": self.offer_after_days,
            "last_scan": self.last_scan,
            "busy": self.busy,
            "schedule_running": self.schedule_running,  # name of the schedule whose run is going on
            # why "Check now", "Run now" of a schedule and "Back up now" of the Backups tab cannot
            # start now (BLOCK_* code, None: possible); the API refuses by the same rule
            "scan_blocker": self.scan_blocker(),
            "run_blocker": self.run_blocker(),
            "backup_blocker": self.backup_run_blocker(),
            # mark of the newest log entry (EventLog.latest): the Logs tab reloads and marks unread
            # entries; the red dot of the tab follows the newest error entry
            "log_latest": self.events.latest(),
            "log_latest_error": self.events.latest("error"),
            # Backups of the device settings: options, a change counter of the list (the
            # Backups tab reloads), totals for the Settings tab and the two running jobs
            "backup_before_install": self.backup_before_install,
            "backup_keep": self.backup_keep,
            "backups_rev": self.backups.rev,
            "backup_totals": self.backups.totals(),
            "backup_keys_store": self.keys_stored,  # option "Store keys of device backups"
            "backup_native_parallel": self.native_parallel,  # device backups at the same time
            "backup_job": self.backup_job,  # never a key (see Backups.take_run_keys)
            # Default configurations: the two options (the second only while the first is on) and
            # the running or last setting of one (never the password)
            "default_config_manage": self.default_config_managed,
            "default_config_passwords_store": self.default_config_passwords_kept,
            "default_config_job": self.default_config_job_view(),
            # The running or last certificate job (set up, replace, remove) until its dialog closes it
            "cert_job": self.cert_job_view(),
            "restore": self.restore_view(),
            "schedule": {
                "days": self.check_days,
                "time": self.check_time,
                "timezone": self.tz_name,
                # while a check is due: its due time (stable between polls)
                "next": int(schedule.next_run(self.schedule, time.time(), self.tz)),
            },
            "scanning": self.checking,
            "progress": dict(self.progress) if self.progress else None,
            # also what is wrong with the stored device passwords (never a password)
            "storage_error": (
                self.storage_error or self.state_warning or self.settings_warning or self.credentials.warning
            ),
            "gen1_enabled": self.gen1_enabled,
            "allow_downgrade": self.allow_downgrade,
            "beta_firmware": self.beta_firmware,
            "schedules": self.schedules_view(),  # Schedules tab (see manager_schedules)
            "host_names": self.resolve_host_names,  # option "Resolve host names" (Host name column)
            "first_start_open": self.first_start_open,  # import question of a fresh installation
            "import_max_mb": self.import_max // 1048576,
            # Card "Getting started" (fresh installation) and the last connection test of the
            # download server, only while it was made with the current download base URL
            "getting_started": self.getting_started,
            "connection_test": self.current_connection_test(),
            # newest complete download by any Shelly during its installation (with the current
            # download base URL): {"at", "device"} or None
            "last_download": self.last_download_view(),
            "test_devices": self.test_devices(),  # devices that can run the connection test
            # host port of the download server (None: switched off or not read from the Supervisor)
            "host_port": self.host_port if self.host_port_known else None,
            "download_base": {
                "url": self.download_base_shown,  # never a user name or password of a refused address
                "issue": self.download_base_issue,
                "message": DOWNLOAD_BASE_MESSAGES.get(self.download_base_issue or ""),
            },
        }

    def current_connection_test(self) -> dict[str, Any] | None:
        """The last connection test, if it was made with the current download base URL."""
        test = self.connection_test
        return test if test is not None and test.get("url") == self.download_base else None

    def current_download(self, served: object) -> int | None:
        """Time of a recorded complete download (served_ok, last_download), if it was made
        with the current download base URL and host port of the download server (a port
        changed outside the app options, e.g. in the app's network settings, counts too;
        a port not known then or now is not compared), else None."""
        if not valid_served(served) or not self.download_base or served["url"] != self.download_base:
            return None
        port = served.get("port")
        if port is not None and self.host_port_known and port != self.host_port:
            return None
        return int(served["at"])

    def last_download_view(self) -> dict[str, Any] | None:
        """The newest complete download of any Shelly for the UI ({"at", "device"}, no
        URL), while it was made with the current download base URL."""
        served = self.last_download
        at = self.current_download(served)
        return None if at is None or served is None else {"at": at, "device": served.get("device")}

    def hide_getting_started(self) -> None:
        """"Hide" on the card "Getting started": it does not come back."""
        self.getting_started = False
        self.save()

    async def device_report(self, device_id: str, app_version: str) -> str:
        """Text of "Details for a bug ticket" for one device (see diagnostics): names and
        addresses masked, no passwords. Nothing is sent anywhere."""
        dev = self.devices[device_id]
        origin = dev.get("origin")
        values = {
            "app": app_version,
            "home_assistant": await self.ha_version(),
            "arch": platform.machine(),
            "device": {**dev, "ip": shelly_net.origin_ip(origin) if origin else None, "cert_state": cert_state(dev)},
            "password_stored": self.credentials.has_device_password(device_id),
            "download_base": self.download_base_shown,  # its host name is masked by the report
            "connection_test": self.current_connection_test(),
            "options": {
                "restrict_downloads": "on" if self.restrict_downloads else "off",
                "backup_before_install": "on" if self.backup_before_install else "off",
                "offer_after_days": self.offer_after_days,
                "beta_firmware": "on" if self.beta_firmware else "off",
                "gen1_updates": "on" if self.gen1_enabled else "off",
            },
        }
        return diagnostics.report(values, self.events.list())

