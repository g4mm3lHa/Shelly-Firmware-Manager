# UI decisions: Backups & Config tab

Part of `docs/UI_DECISIONS.md` (approved, binding; change only with approval, in the same commit
as the UI change). Read when you change the Backups tab, a backup dialog or the restore.

## Tab "Backups & Config" (3.11.0, mockups `3.11.0-backups`, approved 2026-11-22)
- **Tabs (F1):** Devices, Firmware, Schedules, Backups & Config (renamed 3.16.0, approved 2026-12-19), Logs, Settings;
  phones label only the active tab (see `common.md`).
- **Layout (F2):** toolbar with search and filter (All, With backup, No backup, Older than
  30 days), summary "n backups of m devices · size" + lock "Stored encrypted", right
  "Back up now". Card "Backups · n" ("The newest N per device are kept"): one row per
  device (name, model · Gen n, latest backup with reason tag, firmware, "n of N", size,
  icon "Back up <name> now"), a chevron opens its backups (date, reason, firmware,
  contents, size, "Restore", download icon, keep icon, red delete). Card "No Backup · n"
  with the reason per device and "Back up now" (disabled for a removed device and for a
  protected one whose password is not stored). Phones: tiles. No backup at all: one card
  with the explanation.
- **Reasons:** tags Manual, Before update / Before downgrade (with "a → b"), Schedule (with
  its name), Before restore, Uploaded (reason value `uploaded`: a device backup imported as ZIP
  file, which has no reason, approved 2026-12-12); "Imported" as a second tag (not with Uploaded, which says it). Gen 1 without readable actions:
  yellow tag "Actions not readable".
- **Firmware column:** a Gen1 string ("20230913-114008/v1.14.0-gcb84623") wraps right after
  its "/" (build date, then version; a part breaks inside only when it alone is too wide) in
  device rows, backup rows and the device's "Backups" dialog; its tooltip shows the full
  string. The firmware column is wide enough for two lines at 1024 px; phones unchanged.
- **Kept (F8):** pin icon button per backup: grey = "Keep – never remove this backup
  automatically", primary colour = kept (pin + "Kept" after the date); a kept backup is
  never removed automatically and does not count ("n of N + k kept"). The pin replaced
  the lock, which read as password or encryption (live test rc2, approved 2026-11-23).
- **Retention (F7):** one counter for all reasons, setting "Keep backups per device".
- **Removed devices:** a device removed from Home Assistant keeps its backups (tag
  "Removed", no new backup). Backups of a device that is no longer listed stay as a row
  "no longer listed": download and delete only (a device backup may still be restored to
  another device, see "Restore" of device backups).
- **Download (F12 b):** download icon per backup → dialog "Download backup": value list
  (device, backup, contents, file), generated password in a read-only field with copy
  icon, yellow box (sealed with it, shown only here, stored nowhere; as in the store
  export), yellow box about secrets in scripts and webhooks, checkbox "I have saved the password"; blue "Download" enabled only after it.
  After it "Preparing the download …" with a spinner, "Your browser downloads the file …" while
  the server sends the file, then once the last byte is sent the success text ("Your browser
  downloads <file> in a moment."); a refusal (e.g. "Download expired – please
  start it again" after another download was prepared), a transfer broken off ("Transfer
  interrupted", approved 2026-12-12; a request broken off while the link serves another one
  waits up to 10 s for it first – link valid until 30 s after the first complete transfer, at most
  3 requests in 10 min, success kept once shown, as the export in `settings.md`, approved
  2026-12-12), a download the browser does not
  request within 15 s ("The browser did not start the download.") or 30 s without an answer
  of the status route (as the export in `settings.md`) as an error; "Close" (also X, Escape) leads back to the device's "Backups" dialog in every step
  and ends the asking (as the export in `settings.md`, approved 2026-12-11).
- **Import:** button "Import backup" in the device's "Backups" dialog. Step 1: file +
  password, blue "Check file" (enabled with both). Step 2: success icon, value list, check
  list (Seal intact, Same device, Not stored yet – all three green), blue "Import
  backup". A file the check refuses (wrong password, no backup file) brings back step 1
  with the file, the password and the reason (`common.md`, input errors); a file of
  another device or one stored already shows the reason in step 2 ("Close"). Imported backups are marked "Imported" and "Kept"; nothing is changed on the
  device. Device backup (ZIP file, approved 2026-12-12, one button for both; the server tells
  them apart by the content): while a `.zip` file is chosen the password field is hidden (no
  hint of its own, approved 2026-12-12: the general hint names it); "Check file" needs the file
  only (a `.zip` the server takes for an app backup file brings the field back). Step 2: row
  "Backup" = "date · Uploaded", contents "Complete device backup"; check list "Device backup
  (encrypted)", "Same model", "Not stored yet" (green); while keys are stored a section "Key"
  with an optional key field (hint: stored with the backup, only the device checks it at the
  restore – keep it safe anyway; approved 2026-12-12); then a yellow box (origin cannot be
  checked, without a key it is asked at the restore – keep it; a restore always shows
  "Another device of the same model"). Another model: red line "Other model" ("made on a MODEL (APP); this device is
  a MODEL (APP)"), unknown model: red "Model not known", only "Close". Not encrypted, no
  manifest: back to step 1 with the reason.
- **Back up now (F14):** tab button opens the dialog "Back up now" (All Shellys / Selected
  devices, hint text, blue "Back up n devices"). While it runs: progress line with bar and
  the devices done so far; then the result per device as check list (green stored, yellow
  stored with a gap or battery device asleep, red not stored). One device: check line
  with spinner, then a success message. The tab button is greyed out with the reason
  during the full check, a schedule run or a restore (`backup_blocker`); during a backup
  run it opens that run (F9 a, approved 2026-11-29), and after a run whose keys of device
  backups are not saved yet it opens that result with the keys.
- **Back up now with areas (3.12.0, C1 8 c, approved 2026-11-24):** third choice "Areas"
  as in the schedule dialog, resolved to the devices when the run starts.
- **Log (F9 a, approved 2026-11-23):** "Back up now" for multiple devices writes one log
  entry per run ("Backup run · manual · n devices · duration · result"); it opens to one
  line per device (stored with size and parts, asleep, not backed up with the reason) and
  takes the worst result as its colour, an interrupted run is at least a warning. One
  device from its row or dialog keeps its own entry.
- **Running in the background:** a dialog of a run or restore may be closed; a bar above
  the cards names it with "Show" (running) or "Show result" (finished, until the result
  was closed). While keys of device backups wait to be saved, the bar of the finished run
  says so ("… – the keys of the device backups are not saved yet.") and "Show result"
  shows them again (also after a reload or from another browser tab).
- **Delete:** "Delete backup?" with the red trash icon, Cancel / red Delete.

## Restore (3.11.0, mockups `3.11.0-backups`, approved 2026-11-22)
- One device at a time. Title "Restore backup?" with the backup icon in all steps.
- **Step 1:** section Backup (device, backup, firmware then/now), section Check as check
  list ("Same device", "Firmware differs" yellow – allowed, unknown settings are skipped
  and named, F13; "Device reachable"), section "What to restore" with one tick per part and
  its count of differences; "Show differences" opens the table Setting / On the device /
  In the backup with Shelly's own keys in every language (F10); identical parts are greyed
  out. Section "Network and access": "Wi-Fi and network settings" unticked by default (F3);
  ticked → red box; if the backup names another Wi-Fi (SSID) than the device, the box
  gets one more paragraph per name: both names, the Wi-Fi password is not part of the
  backup and stays as it is on the device, which may become unreachable (F5 a, approved
  2026-11-23). "Password protection" only shows identical / differs, never restored.
  Hint: passwords are never part of a backup. Blue "Continue".
- **Removal (F4):** a chosen part is made equal to the backup; what exists only on the
  device is listed as "is removed".
- **Step 2:** value list of the changes, yellow box (backup "Before restore" is stored
  first, F5; restart, scripts), with the network tick a required checkbox; "Back" / red
  "Restore".
- **Progress (no mockup):** check list with one line per step (backup "Before restore", the chosen
  parts, restart if needed, reading the settings again): done green, running with
  spinner, waiting grey – like the lines of the installation dialog.
- **Result:** message icon, check list per part (applied and read back / not applied with
  reason / restart), hint naming the "Before restore" backup.
- **Another device:** red check line "Another device", only "Close". Device not
  reachable: red check line, only "Close" (the comparison needs the device).

## Device backups (native) (3.15.0, PLAN.md decisions 1-11, mockups `3.15.0-native-backup` sheets 1-6)
- **Kind:** an additional kind next to the app backup, which stays the default. Only a
  device detected for sure (Gen2+, firmware 2.2.0 or later, no battery device,
  `Sys.CreateBackup` in `Shelly.ListMethods`) makes one; any other device gets an app backup
  without restart (yellow line "App backup stored (…)" in the result). No main switch.
- **Marks:** only a device backup has a tag: green "Device backup (native)"; contents
  "Complete device backup". Same counter "Keep backups per device"; no filter of its own.
- **Back up now:** section "Backup type" on top (App backup preselected, Device backup
  (native) with its text); with the device backup a yellow hint (restart, key, fallback,
  the setting that stores keys). Device list tags "Device backup possible" / "App backup
  only" only where known for sure. One device (its row, its "Backups" dialog): always the
  small dialog "Back up <name>" with the same choice; unless the device is detected for sure,
  "Device backup (native)" is greyed out with the reason below its text (Gen 1, battery
  device, does not list device backups, not known yet – check it first) and a hint announces
  the app backup ("This device gets an app backup – it is not restarted."); with the device
  backup chosen, the yellow note says that a device that does not offer one when asked gets
  an app backup without restart (BEFUNDE-rc1 A2, approved 2026-12-04).
- **Progress and result:** one device shows its steps (creating, restarting, waiting,
  downloading, storing); before the first step "Checking the device …". A device that gets an
  app backup instead shows no step but the line "Storing an app backup instead" with the
  reason, and its result keeps the yellow line (BEFUNDE-rc1 F2). Result "n of m devices backed up (x device backups, y app
  backups)". Keys not stored: section "Keys of the device backups" with one row per device
  (name, key, copy icon), "Copy all" top right above the list with the copy icon (lines
  "Device: key"), yellow box (kept only until the tick below, not stored, lost when the
  app restarts; Wi-Fi passwords inside, keep apart, the setting); the dialog closes (also X and Escape) only after the tick "I have saved the
  key(s)"; a close by the browser itself (Escape pressed again and again, the back gesture)
  opens it again. Only that close lets the server forget the keys; until then they can be
  fetched again and no new run starts (refusal names the result of the run). Fetching the
  keys fails: red message "The keys of the device backups could not be fetched: …" with a
  hint that they stay until confirmed, "Close" (keeps the run and its keys) and blue "Try
  again"; once the keys were confirmed elsewhere (another tab) or the app restarted (answer
  409), the yellow message says that no keys are waiting, without that hint and with
  "Close" only. Keys stored: one line that says so.
- **Show key:** while keys are stored, a key icon per device backup opens "Key of the
  device backup": hidden key, "Show" fetches it (POST, no-store), copy icon, yellow box
  (whoever has key and file reads everything; not in the log).
- **Keys in the backup export (BEFUNDE-rc1 A4; moved from the store export to "Export
  backups" in the card "Backups" of the Settings tab, BEFUNDE-rc2 A1):** the export carries
  device backups without their keys; while it holds device backups, the backup export dialog
  has section "Keys of the device backups" (hint: without its key a device backup cannot be restored after an import) with
  "Show stored keys": a click fetches every stored key (POST, no-store; log entry with the
  count only) and lists them like the result of a run (row "device · date", copy icon per
  row, "Copy all" above), then the yellow box about Wi-Fi passwords; none stored: "No keys of
  device backups are stored in this app." No file.
- **Download:** the device's own ZIP; dialog with value list (type Device backup
  (native)), yellow box (device key, not an app password; without the key no restore),
  with stored keys a section "Key of the backup" (hidden, "Show key"); "Download" only after
  the tick "I understand"; the download is followed in the dialog with the same steps and errors as for an app
  backup (approved 2026-12-31). Such a file can be
  imported again with "Import backup" (see Import).
- **Restore:** title "Restore device backup?"; section "Restore to" (select): the backup's
  own device preselected while it is listed (marked "(device of the backup)"), else
  "Choose a device"; offered are only listed devices of the same model with sure device
  backup support (as in the lists) that are not removed (PLAN.md 21); busy ones are offered
  and the check says why not. A refusal of the preselected own device (busy, certificate,
  another device at its address) is a red check line below the choice, never a dialog
  without it. Only the chosen device is restored: another MAC address at its address is
  refused (preview and restore). The check list and the key refer to the chosen device; a
  change reads it again. Own device no longer listed: Restore stays enabled for device
  backups (app backups: own device only). Check list: same device (green) or "Another
  device of the same model" (yellow: cloud, Bluetooth pairings and Matter set up again;
  always for an uploaded device backup, also in the result),
  another model (red, only "Close"), firmware supports the restore, reachable, key stored
  in this app (then section "Key" with the hint "The stored key is used.", BEFUNDE-rc1 A3;
  else a required key field). Red box (file system erased, ALL replaced,
  immediate restart; app backup "Before restore" first, no restart) with the required tick
  "I know the device is erased and restarts at once"; red "Restore" enabled after it.
  Progress: Before restore, upload, restore, waiting for the device. Result in three kinds:
  restored (green, line "Restart": the device restarted and answers again; yellow for
  another device of the model), not confirmed (yellow "…sent, but no restart of the device
  was detected – check the device.", line "Restart": no restart detected; red "…written,
  but the device did not answer again." when it never answered) and not restored (red "…not
  restored – the restore command did not reach the device.", line "Restore").

## "Set default config": default configurations of multiple devices (3.16.0, mockups `3.16.0` sheets 24-30, approved 2026-12-19; own button approved 2026-12-19)
- **Button:** "Set default config" (MDI file-cog) in the toolbar right of "Back up now" (`#bk-config`), only while
  "Manage default configurations" is on. Greyed out with the reason like "Back up now" (`backup_blocker`); while a run
  of any kind exists (running, or its result not looked at yet) it opens that run (progress or result), as "Back up now"
  does (approved 2026-12-27). "Back up now" offers only App backup and Device backup (native).
- **Dialog "Set default config"** (title icon file-cog): intro "Each Shelly keeps a copy of its whole setup on itself;
  a factory reset then restores that setup instead of emptying the device. Nothing is stored in this app. Every device
  restarts once. Needs firmware 2.2.0 or later." No "All Shellys" / "Areas" choice: the devices are a tick list.
- **List (section Devices):** "All devices without a default configuration (n of m)"; a device without one is ticked,
  "Gen n · no default configuration", "→ set default configuration"; with one and a stored password unticked
  "set on <time> – tick to replace it", ticked "→ replace with the current setup". "n not possible" folded with the
  reason: not on Gen 1, needs firmware 2.2.0 or later, not supported by this device (battery device, or firmware
  2.2.0 or later without the function; approved 2026-12-23), "set – its password is not stored in this app; replace it in
  the dialog of the device", status unknown – check first, busy.
- **Password section** (two fields, hint) only while a ticked device has no default configuration; stored passwords
  are used for replaced devices. Yellow box (restart one after the other, access data after a factory reset), required
  tick "I understand that the devices restart now and that a factory reset no longer empties them", Cancel and blue
  "Set on n devices" (enabled once a device is ticked, the tick is given and the passwords are typed where needed).
- **Progress and result** (title "Set default config", icon file-cog): "Setting default configurations … x of n
  devices" with a bar and a list; the tab bar and "Show" lead back, "Show result" after the end. Result "n of m devices
  now have a default configuration of today's setup (k replaced)." with one line per device ("Default configuration
  set · confirmed by the device", "Replaced with the current setup · confirmed by the device", "Not set – <error>"), a
  hint on the password and the blue "Close". A device whose new password could not be stored has a yellow line instead
  ("The password could not be stored in this app – keep it in a safe place." and the error); the hint on the password is
  then left out (approved 2026-12-27).
## German (F17)
Backups, Jetzt sichern, Wiederherstellen, Anlass, Behalten, Vor Update, Kein Backup.
