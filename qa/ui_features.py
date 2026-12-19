"""Feature UI checks (Playwright) against the demo servers – one runner for all
feature suites; the checks live in qa/features/ (base.py: shared helpers; one module per area).

Suites, in this order (the last three change the demo state in their last case):
- download_url_hint   Settings: hints for download_base_url (LAN IP, public IP,
                      credentials, query, localhost, host names). Demo "idle" on 8801.
- setting_help        Settings: help texts as tooltips of the setting name and its
                      i-icon (mouse, keyboard, touch). Demo "idle" on 8801.
- download_url_notice notice for a missing / public-IP download base URL, device
                      progress of a Gen2+ installation. Demos "missing" 8804, "public" 8807.
- download_url_suggestion  empty download base URL pre-filled from the browser's private LAN
                      IP address (not for host names, public IPs, localhost). Demo "missing" 8804.
- schedules           Schedules tab (cards, error in the schedule dialog), "Install at" in
                      the installation dialog (button, 7-day range), a scheduled
                      installation in the device list (downgrade blocked), a running
                      downgrade (state faked) and the German layout (no overflow, tabs,
                      Install beside its pill). Demo "features" on 8805, nothing saved.
- log_kinds           Logs tab: every entry kind and variant of qa/features/log_kinds.json (served for
                      /api/logs) on a desktop and a phone, compared with the text snapshot
                      qa/features/log_kinds.txt (deleted: written again from the current code).
                      Demo "idle" on 8801, nothing saved.
- device_settings     one setting on multiple devices: Settings cards "Device Settings", "Home
                      Assistant" and "Action icons", dialog "Device settings" (list, not
                      possible, confirmation, working, result, Restart now), the popup button
                      "… on multiple devices", HTTPS certificates on multiple devices (progress,
                      result), "Certificate sent to the Shelly", the log entry of a run, phone
                      tiles with chosen icons, the tab strip at 360 px and "Back up now" with
                      "Default configuration". Demo "features" on 8805; every write and the runs
                      are answered by the suite (nothing changes in the demo).
- firmware_store      downgrade from the device menu, upload, two-step delete, the
                      Install button behind a device and the changelog icon in the
                      Firmware tab; Install button and "Updated" in the device list,
                      state colours of the action icons, log grouping and deleting
                      log entries; failed installation in the updates card, dialog
                      sections, phone tile layout, no tooltip after a tap,
                      user in the log tile; devices stay in the updates card while
                      checked, Ignored label size on phones; action popups with status strip,
                      websocket debug icon, tooltips of the device names and tooltips on
                      touch, Firmware-tab labels and dialog title icons; sorting per
                      browser and the Firmware-tab downgrade, downgrades switched off;
                      "Test now" of the line "Download server" preselects the one device
                      (_test_now_device); Gen2+ build suffix cut in the Firmware column of
                      table and tile, tooltip with the full strings, pre-release kept, Gen1
                      unchanged (_short_versions); section "Device health" of the device
                      details (_device_health: tiles, weak signal, overtemperature, asleep,
                      not readable, not available, reading); soft edges of the table at
                      800 px with touch (classes at start, middle, end; mask), none with a
                      mouse or at 1440 px (_touch_fade); section "HTTPS certificate" of the device
                      details and the dialogs set up / replace / remove, the last viewport runs
                      the jobs on the demo's Shelly in memory (_cert_actions; a removal without a
                      factory certificate goes straight back to HTTP; password sentence of the
                      removal: _remove_password); card "Recently Updated" (_recently_updated);
                      "Try again" at a new address with the line "Check" (_try_again).
                      Demo "features" on 8805 (and "idle" 8801, "missing" 8804).
- store_transfer      Settings block "Firmware store" and card "Device Passwords",
                      export (password once, download), import (check, counts,
                      confirm), passwords of several devices (selection, steps,
                      confirmation), first-start question with both imports and
                      notice bar, files above the Ingress limit sent in parts; block
                      "Backup store" in the card Backups (export, each import refuses
                      the file of the other, import of the stored backups); export
                      failures (export replaced by another tab: reason in the dialog;
                      "Preparing the export …" with spinner; failed status requests
                      asked again; not started after 15 s). Demos
                      "idle" 8801, "first" 8806 (Skip changes it: last case only) and
                      "features" 8808 (backup store, stores nothing new).
- backups             Backups tab (cards, rows, reasons), "Backups" dialog of a device, restore
                      (differences, network tick, progress, result), download and import of
                      one backup, "Back up now", check line of the installation dialog,
                      unread mark of the Logs tab, page behind an open dialog, six tabs in
                      English and German. Demo "features" on 8808 (own demo: it changes it).
Modules: setting_help, download_url (hint + notice), schedules, logs (log_kinds), device_settings, store_transfer, backups; firmware_store runs the area
modules devices, firmware_tab and logs. Open only the module of the area you work on.
Usage: python qa/ui_features.py <shots-dir> [--full] [suite ...]   (qa/run_ui.py starts
the demos; --full: all viewports of firmware_store, final gate)
Every suite checks: no horizontal overflow, no console errors; screenshots go to
<shots-dir>."""

import sys
from pathlib import Path

from common import launch
from features.backups import backups
from features.base import SUITE, results
from features.device_settings import device_settings
from features.download_url import download_url_hint, download_url_notice, download_url_suggestion
from features.firmware_store import firmware_store
from features.logs import log_kinds
from features.schedules import schedules
from features.setting_help import setting_help
from features.store_transfer import store_transfer
from playwright.sync_api import sync_playwright

SUITES = {"download_url_hint": download_url_hint, "setting_help": setting_help, "download_url_notice": download_url_notice,
          "download_url_suggestion": download_url_suggestion, "schedules": schedules,
          "log_kinds": log_kinds, "device_settings": device_settings, "firmware_store": firmware_store, "store_transfer": store_transfer, "backups": backups}


def main():
    """Run the selected suites (default: all, in the documented order)."""
    args = [a for a in sys.argv[1:] if a != "--full"]
    out = Path(args[0] if args else "shots")
    out.mkdir(parents=True, exist_ok=True)
    selected = args[1:] or list(SUITES)
    with sync_playwright() as pw:
        browser = launch(pw)
        for name in selected:
            SUITE[0] = name
            SUITES[name](browser, out)
        browser.close()
    failed = [r for r in results if not r[1]]
    for name in selected:
        mine = [r for r in results if r[0].startswith(name + ":")]
        print(f"{name}: {sum(r[1] for r in mine)}/{len(mine)} passed")
    for name, _ok, detail in failed:
        print("FAIL", name, detail)
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
