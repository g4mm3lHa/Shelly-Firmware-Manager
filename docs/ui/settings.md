# UI decisions: Settings tab

Part of `docs/UI_DECISIONS.md` (approved, binding; change only with approval, in the same commit
as the UI change). Read when you change the Settings tab, the firmware store or backup store dialogs, device passwords or setting help texts.

## Settings tab
- Settings tab design approved.
- **Settings cards (3.5.0; Device Passwords first since 2026-11-22):** Device Passwords, Device Settings (3.16.0), Checks, Download Server (download base URL, serve only to
  known Shellys), Firmware & Storage (Gen1 updates, Allow downgrades – ticking it opens the
  popup "Allow downgrades?", see `devices.md`, block
  "Firmware store" with export/import, Max. import size), Backups (3.11.0, F16: "Back up
  before every installation", on; "Keep backups per device", 10, 1–50, with the note how
  many backups are stored; after it the block "Backup store" with "Export backups" /
  "Import backups" – BEFUNDE-rc2 A1: the backups no longer travel with the firmware store;
  3.15.0, PLAN.md decisions 4-5: "Store keys
  of device backups", off, and "Devices backed up at the same time (device backups)", 1,
  1–5, both without a restart; PLAN.md points 12 and 15: "Manage default configurations", off, and
  "Store passwords of default configurations", off, greyed out while the first is off, both
  without a restart), Home Assistant (3.16.0), Logs, Advanced (Max.
  parallel installations, Resolve host names, Pinned certificates; 3.8.0, mockup
  `3.8.0-hostname` B). Option labels with "Max." in front. Units in texts always "MB".
- **Store keys of device backups (3.15.0, PLAN.md decision 5):** ticking it opens "Store keys of
  device backups?" (what it changes, yellow box: whoever reads the app data can decrypt the
  keys; only new backups are covered; Cancel / blue "Store keys"); unticking opens "Stop storing
  keys?" (stored keys are deleted on save, red box: schedules of device backups are paused,
  "Show key" disappears; Cancel / red "Delete keys"). Cancel restores the tick; the change
  applies with "Save settings".
- **Default configurations (3.15.0, PLAN.md points 12, 13a, 15, mockups `3.15.0-native-backup/7`, `11`):**
  ticking "Manage default configurations" opens "Manage default configurations?" (what the
  Devices tab offers, yellow box: the setup incl. Wi-Fi access data stays on the Shelly after a
  factory reset, own password, without it only a reset to the true factory settings on the
  device itself removes it; how this works depends on the model – see its manual, for example
  holding the button for 30 seconds (approved 2026-12-31); tick "Also store these passwords in this app (encrypted, like the device
  passwords)" – sets "Store passwords of default configurations"; hint that this setting can be
  changed any time; Cancel / blue "Turn on"). Unticking it unticks and greys out "Store
  passwords …"; while passwords are stored (saved value) it opens "Stop managing default
  configurations?" (stored passwords are deleted on save, red box; Cancel / red "Delete
  passwords"). Unticking "Store passwords …" while passwords are stored opens "Stop storing
  passwords?" (same buttons); ticking it while none are stored opens "Store passwords of default
  configurations?" (3.15.0-rc1 findings A7: stored encrypted in this app like the device
  passwords, replacing and removing then use them automatically; yellow box: whoever reads the
  app data can decrypt them; Cancel / blue "Store passwords"; Cancel leaves it off). The tick of
  "Manage default configurations?" sets it without this popup. Cancel restores the ticks, and so does
  ticking "Manage …" again before the save (back to its saved value: "Store passwords …" gets its
  earlier tick back); the change applies with "Save settings".
- **Base colour (live test 3.13.0-rc2, finding D; mockup `3.13.0-grundfarbe` variant B, approved
  2026-11-26):** card "Display", row "Base colour" below "Language", with the i-icon help
  "Colour of the surfaces, buttons and links of this app. Default: neutral grey surfaces;
  buttons and links in the colour of the Home Assistant theme." Six round dots in a row, one
  radio group: Default (half light grey, half dark grey), Blue #03a9f4, Teal #00897b, Green
  #558b2f, Violet #7e57c2, Orange #ef6c00; the chosen dot has a ring, its name follows the dots
  in secondary text; every dot has its name as accessible name and tooltip, a visible focus ring
  and a 44 px touch target on phones. Choosing a dot previews the colour in the whole page at
  once and shows "Unsaved changes"; it is saved with "Save settings" (app option `base_color`,
  all browsers) and shown from the first paint after that. A save that changes only the base
  colour does not restart the app (approved 2026-11-26): the
  dialog "Save settings?" has no restart hint and the button "Save", then it closes, the form
  shows the saved settings and a toast "Settings saved" appears; with other changes it stays
  "Save & restart". White text on filled buttons stays for every colour (2 a). Leaving the tab without saving
  ("Discard" in the dialog "Unsaved changes") or a new form from the saved settings shows the
  saved colour again. Default after the update: "Default" (no choice
  "Same as Home Assistant"). Default = surfaces neutral from the text colour, accents in the
  theme's primary colour; a colour replaces the primary colour for surfaces and accents.
  Hint under the card: "The language applies at once and only in this browser – no “Save
  settings” needed. The base colour is saved with “Save settings” for all browsers. Logs, error
  messages and the documentation stay English."
- **Inner surface (live test 3.13.0-rc1, variant B, approved 2026-11-25):** the options of
  each settings card stand on one inner surface in the card background (radius 12, 8 px
  from the card edge, inside 14 / 12 px, phones 12 px), like the rows of the other tabs on
  their tinted card; the card head stays on the tint.
- **Columns (live test 3.10.0-rc1, approved 2026-11-22):** the cards fill independent column stacks
  (no shared row heights): three columns from 1600 px, two from 1168 px, else one; card n
  goes to column n mod columns, so the order reads left to right as before.
- **Save area and unsaved changes (live test 3.13.0-rc3, findings F and G, approved 2026-11-26
  without mockup):** the save area ("Unsaved changes" hint, button "Save settings") stands twice
  in the same state: above the cards on the right (phones: full width over the first card, as a
  bar like the one below, not sticky) and below the cards (phones: the sticky bar); the hint
  shows only while the form holds a change, the button always. Leaving the tab (also clicking
  the Settings tab again or "Open settings") or choosing a new language while the form holds
  a change opens the dialog "Unsaved changes" with "The settings are not saved yet.": "Discard"
  takes the step and drops the changes; the blue "Save" runs the normal save flow ("Save
  settings?", Cancel stays on the tab) and takes the step after it – without a restart at
  once, with a restart the page opens the chosen tab (a new language: the Settings tab in that
  language) after the reload; the X and Escape stay on the tab with the changes. A suggested
  download base URL counts as a change. No browser warning when the page is closed.
- **Language change (live test 3.13.0-rc3, finding E, approved 2026-11-26):** the page reloads in
  the new language on the Settings tab (marker `#settings`, as after saving).
- **Changelog hint (3.5.0, 2026-11-19):** last line of the Settings tab, below
  the Save area: hint "What changed in each version: open the app page in Home
  Assistant and choose “Changelog” next to the version." – the link opens the info
  page of the app in the whole window (`/config/app/<slug>/info`, slug from the
  Supervisor; the list of apps until it is known). The Configuration tab of the app page holds
  only the hint field "settings" (name "All settings: open the app → tab “Settings”",
  help text that this page has no further options; no effect – HA shows no links there,
  3.11.1, approved 2026-11-23); all options are in the Settings tab.

## Firmware store and device passwords (approved 2026-11-19, 3.4.0)
- **Entry points (8a B, 7a B; places changed in 3.5.0):** Settings tab: block
  "Firmware store" in the card "Firmware & Storage" (buttons "Export firmware" /
  "Import firmware" with export/import icons before the text; their dialogs carry the same
  titles, approved 2026-12-04) and card "Device Passwords"
  (button "Device passwords" with lock icon; buttons without "…" since 2026-11-22). Block
  "Backup store" in the card "Backups" after "Keep backups per device" (buttons "Export
  backups" / "Import backups" with the same icons; BEFUNDE-rc2 A1).
- **Export (8b B):** dialog with value list (files with downloaded/uploaded, size, file
  name), the generated password in a read-only field with copy icon (shown only here;
  if the browser refuses copying, the field's text is selected),
  yellow box that it seals and is stored nowhere (live test rc5), checkbox "I have saved the password";
  "Export" is enabled only after it and starts the browser download. A prepared export
  that is older than its download period is refused in the dialog ("Export expired –
  please start it again.", 2026-11-21); too little free disk space is reported when the
  dialog opens. After "Export" the dialog shows "Preparing the export …" with a spinner and
  asks the server every second how the download goes (status route of the token); while the
  server sends the file it shows "Your browser downloads the file …" with the spinner and keeps
  asking until the end: the last byte sent shows the success text (whether the browser saves it,
  the page cannot see); a transfer of any length is followed as long as the server answers
  (approved 2026-12-12). A refusal or a failure replaces it with the reason as
  an error (e.g. "Export expired – please start it again" after an export of another tab that
  was not started yet – an export already started keeps its own outcome, "Not enough free disk
  space for the export", "Export failed – see the app log", "Transfer interrupted" when the
  connection closes while the file is built or sent and the link serves no further request). The
  link stays valid until 30 s after the first complete transfer, at most 3 requests within the
  10 min; every request gets its own file. The 30 s serve the download manager's request when
  Home Assistant's Ingress proxy already read a small answer (under about 4 MB) completely for the
  request the app broke off; the dialog shows success at the first complete transfer and keeps it,
  whatever a later request of the link does (approved 2026-12-12). A request broken off while the
  link serves another one (the Home Assistant app on Android reads only the start of the answer,
  breaks it off and hands the link to the download manager of the system, which asks for it again)
  leaves the dialog waiting (same text, spinner) for up to 10 s for that request; without one it
  shows "Transfer interrupted" (approved 2026-12-12); a download the browser does not request within
  15 s: "The browser did not start the download."; a status request that fails (network,
  Ingress) is asked again, after 30 s without an answer: "The app did not answer – check the
  downloads of your browser." Closing the dialog ends the asking. The outcome is kept in memory for
  a short time only, never stored and no entry of the Logs tab (approved 2026-12-11). The firmware store export holds firmware only; its hint names the own
  export of the backups in the card "Backups" (BEFUNDE-rc2 A1).
- **Backup export (BEFUNDE-rc2 A1, no mockup – the dialog of the firmware store export one to
  one):** "Export backups": value list (backups of device settings, with the device backups
  among them, size, file name), its own generated password (copy icon, shown only here), the
  same yellow seal box, "I have saved the password", "Export" only after it; the expiry check,
  the free-space refusal and "Preparing the export …" with its outcome as above; "No backups stored – nothing to export" when the dialog
  opens. While the export holds device backups, a section "Keys of the device backups" with
  "Show stored keys" lists the keys stored in this app (see `backups.md`, keys in the backup
  export; BEFUNDE-rc1 A4).
- **Import (8c A):** step 1 file + password + "Check file" (the hint names the maximum
  import size). Step 2: success icon, value list (file, exported, size), section
  "Result" with counts new / already stored – data added if missing / conflict – stored
  file kept; each group expandable, conflicts expanded; button "Import N files"
  ("Finish import" without new files). Errors as error message. A combined export of an
  earlier version (firmware and backups in one file): the store import takes the firmware,
  names the backups in a hint (use "Import backups") and the result counts them as left out;
  a file holding backups only is refused in step 1 (BEFUNDE-rc2 A1).
- **Backup import (BEFUNDE-rc2 A1, steps of 8c A):** "Import backups": step 1 file + password
  + "Check file" (hint: a file of "Export backups", or a firmware store export of an earlier
  version that holds backups; maximum import size; yellow box "Import only backups you
  exported yourself …"), sent in parts like the store import. Step 2: success icon, value list
  (file, exported, size, "n in the file · m new"), a hint when a combined file also holds
  firmware (not imported here – use "Import firmware"), the hint about the marks ("Imported",
  "Kept" kept), the trust tick, button "Import n backups" ("Finish import" without new
  ones). Result: "n backups of device settings imported", already stored, damaged ones left
  out (yellow), firmware files left out. A file holding the firmware store only is refused in
  step 1.
- **First start (8d both; both imports: BEFUNDE-rc2 A1 / Q5b):** dialog "Welcome – import a
  firmware store or backups?" (Skip / Import backups / blue Import firmware; no check runs before
  one is chosen) once per browser; then the yellow notice bar with the same buttons (Import
  firmware, Import backups, Skip) until answered (it takes precedence over the download base URL
  notice). An import started from either keeps the question open: Cancel of its step 1 or 2
  returns to the welcome dialog (from the notice bar: closes), its result comes back into the
  welcome dialog (success or warning line), which then offers the other import and "Close"
  (also X / Escape) instead of "Skip"; closing it answers the question ("No check runs until
  you close this dialog."). "Check now" is disabled with a tooltip; empty device list: "they
  are found by the first check".
- **Device passwords for multiple devices (7b, mockup `Passwoerter_Dialog_final`):**
  sections Action (store existing / set password, set preselected), Devices ("All
  devices that fit (n of m)", one row per device with name, "Gen n · protection state"
  and the step "→ enable protection" / "→ change password" right; devices that do not fit are
  greyed out with the reason, also right (2026-11-22, U13)), Password (+ repeat for set), "Store in this app"
  (unchecked → red box), yellow "Keep the password safe" box. Blue button "Continue"
  (dialog rule b, 2026-11-22) → second confirmation with "I have stored the password
  securely" and the red button "Set on n devices" →
  result per device (green check / red X / yellow "!" skipped) plus the yellow HA
  Shelly integration reminder.
- **Details confirmed with the live test of 3.4.0-rc1:** "Store the existing password"
  for multiple devices also gets a second confirmation (without "stored securely"),
  button "Test & store" (blue); busy devices (installing, being checked, no
  IP) are greyed out with "busy or not reachable – try again later"; a password over 50
  characters is refused in the dialog while a Gen1 device is selected; the log entries
  of export, import and the skipped first start appear under the filter "All" only; those of
  the backup export and import (kind backup, no device) also under "Backups".
- **Gen1 user name for multiple devices (issue #26, spec of 2026-11-30):** section
  Password: optional field "Username (Gen1)" (prefilled `admin`) with the hint "Gen1
  devices whose password is changed keep their user name; Gen2+ devices always use
  “admin”." above the password, shown only while a ticked device is Gen1 (both actions);
  the password label is then "Password", else "Password (user “admin”)". The name is sent
  only while the field shows and is checked like in the single-device dialog.
- **Upload progress (3.4.1):** firmware upload, store import and backup import send the file in parts
  and show "Uploading <file> … n %" in the dialog, then "Checking <file> …" (import).

## Offer delay, previous version, import (3.9.0, mockups `3.9.0`, approved 2026-11-22)
- **Options (F1):** "Offer updates only after (days)" in "Checks" after "Check time";
  "Keep installed versions" in "Firmware & Storage" after "Allow downgrades", below it
  the line "n installed versions: x are stored (MB), y are downloaded at the next check
  (about z MB each). Free: …" (hidden while no version counts).
- **Import (F16):** yellow box "Import only a store you exported yourself …" in step 1 (the
  backup import: "Import only backups you exported yourself …"; the first-start dialog: "Import
  only files you exported yourself …", BEFUNDE-rc2 A1); step 2 without the source per file, group "new – will be
  stored as “Imported”", hint that every file is stored as "Imported", checkbox "I created
  this export myself or I trust its source" – the import button is enabled only then;
  result "n new files stored as “Imported”". Export and its log entry count
  "imported" too.

## Setting help and download base URL hints (2026-11-17)
- Settings tab: help texts not shown under the fields; i-icon (16 px) next to the
  setting name, tooltip on mouse hover over name or icon and on keyboard focus of the
  icon; touch: tap on name or icon toggles it (tap elsewhere or scrolling hides it), a
  touch tap on the name does not focus/toggle the control (desktop click unchanged);
  the help icon has a 44 px touch target on phones. The text stays the field's
  `aria-describedby` (visually hidden); the live warning of the download base URL stays
  under the field. It names the reason while typing: "Not accepted: this IP address is
  not in a private network (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7). Use
  the LAN IP of Home Assistant.", "Not accepted: the address must not contain a user
  name or password." and "… a query (?…) or a fragment (#…)."; host names and
  localhost keep the advice to use the LAN IP. The hint judges the typed text (number forms
  such as 3232235778 count as non-private IP addresses, as on the server); other format
  errors (spaces, non-ASCII, bad host name) get no hint, the server names them on save. A stored address with a non-private IP
  shows the notice above the tabs (message of the server, only "Open settings") and
  installations stay disabled. A stored address with odd
  characters, a bad host name, another scheme, an invalid port, a user name or password, a
  query or a fragment shows the same notice with the message "Installations are
  disabled: the download base URL is not a valid address (http(s)://host:port, letters,
  digits, dots and hyphens in the host). Correct it in the Settings tab." (approved).
- **Suggested download base URL (2026-11-21):** an empty download base URL field is filled with
  `http://<host>:8098`, the host being the address the page was opened with, only if that host is an
  IP address in a private network (never a host name, public address or localhost). It counts as an
  unsaved change ("Unsaved changes" shows); nothing is saved until the user clicks Save. Grey note under
  the field while it holds the suggestion: "Suggestion from the address of this page – please check it
  before saving." (approved 2026-11-21); it disappears when the user edits the field.

## Connection test of the download server (3.12.0, mockups `3.12.0-ui` A1, approved 2026-11-24)
- **Host port (2026-11-24):** first field of the
  card "Download Server" (number, default 8098), read from Home Assistant each time the tab
  loads. Line below: the port check on saving; "switched off in Home Assistant" (empty field)
  or "could not be read" (field disabled, pointer to the Configuration tab). Typing a new
  port changes the port of the download base URL while it uses the previous port. The save
  dialog adds a yellow box "The app restarts with port …"; a port in use is refused.
- **Port warning (live test 3.12.0-rc3, 2a):** yellow line under the download base URL
  (with the other live hints) while its port – typed, or 80/443 by the scheme – differs from
  the host port field; live while typing in either field, saving stays possible; none while
  the host port is unknown or empty.
- **After saving (live test 3.12.0-rc3, 1a):** the page reloads after the app restart on the
  Settings tab (marker `#settings` in the address, removed at the start; after "Save" in the
  dialog "Unsaved changes" the marker of the chosen tab); a normal reload opens Devices.
- **Texts with the port:** help of the download base URL ("+ the host port above") and Getting
  started name the real host port; the
  connection test names the port cause only while the address port differs from it.
- **Row (1 a):** below the download base URL: "Test connection" (play icon) and the last
  result: green "Reachable · last tested <time> with <device>", red "Not reachable · …" or
  grey "Not tested yet"; shown while the result belongs to the saved address. The button is
  disabled with the tooltip "Save first" while the field holds an unsaved change, and with
  the notice text while installations are disabled by the address.
- **Dialog (play icon):** intro, section Test (Download base URL, select "Test device":
  "Automatic (first reachable device of Gen 2 or newer)" and the devices that can test),
  hint about Gen 1 and the one-time test address; Cancel / blue "Start test". Running and
  result: check lines Download base URL, Download server, "Fetch by <device> (<ip>)";
  reachable: green message; not reachable: red message, the error (server text shown
  translated in the page language; a device error as readable text with its codes, e.g.
  "connection error (Shelly code -114 / -14)"; the log entry and the bug ticket text stay
  English, the raw answer only there), "Common causes" (the
  port cause names the port of the saved address) and the hint about the port; Close / blue
  "Test again". Without a Gen2+
  device: yellow message "No Shelly of Gen 2 or newer is known yet …".
- **Installation dialog (1 a):** yellow check line "Download server" with "Test now" at the
  top of "Before installing" while no test with the current address succeeded; green with
  the date after a complete download from the server during an installation (this Shelly,
  else another one; details in `devices.md`, installation dialog).

## Device settings, Home Assistant sensors, action icons (3.16.0, mockups `3.16.0`, approved 2026-12-19)
- **Card "Device Settings"** after "Device Passwords": text "Apply one setting to multiple devices in one step: NTP
  server, eco mode, cloud, Bluetooth, websocket debug log, access point off or HTTPS certificates (each device is set
  and read back on its own).", button "Device settings" (MDI "tune"). The hint of "Device Passwords" says "multiple
  devices".
- **Dialog "Device settings" (title icon tune in all steps):** sections Setting (select: NTP server, Eco mode, Cloud,
  Bluetooth, Websocket debug log, Access point, HTTPS certificate), New value (radios "Turn on" / "Turn off"; NTP: text
  field with hint; Access point: fixed "Off" with hint), Devices (like the device passwords: "All devices that fit
  (n of m)", row with name, "Gen n · now: <value>" and "→ turn off" right; devices that already have the value follow
  without tick as "already off/on/set" and can be ticked; "n not possible" folded, row "Gen n" with the reason: not
  supported by this device, Bluetooth runs automatically – no switch, not on Gen 1, battery device asleep, not
  reachable or an error at the last check (each "– check it first"), value unknown – reload device info, busy), a hint
  per setting (Cloud text; yellow Bluetooth proxy box only when turning off; always "Every device is set and read back
  on its own. No device is restarted automatically."). Blue "Continue" opens the question ("Turn <setting> off on n
  devices?", names, Setting / New value) with "Back" (to the dialog, ticks kept) and red "Apply to n devices"; then a
  spinner with "Working on n devices …", then the result (see `devices.md`). The dialog is locked while the run works
  (X and Escape do nothing, "Close" is greyed out) until its result or an error is shown.
- **Start from the Settings card (approved 2026-12-19):** the select starts with "Choose action" (it leaves the list
  after the first choice); nothing is preset. New value, Devices and the hints show once a setting is chosen; the
  switch radios start unticked and the devices show once a value is chosen; NTP needs a server in the field: the devices show once a server is
  typed (approved 2026-12-31). Devices removed from Home Assistant are not listed; ticks the user changed are
  kept while typing and after "Back". "Continue"
  is enabled once a setting, a value and at least one device are chosen. From a popup setting and value stay preset.
- **Card "Home Assistant"** between "Backups" and "Logs": ticks "Sensors in Home Assistant" and "Device list in the
  update sensor" (greyed out while the first is unticked; no popup; both apply without a restart).
  Third tick "Start installations with an event" (approved 2026-12-31): greyed out like the second (its
  tick is kept); ticking it opens "Start installations with an event?" (icon chip, one sentence, the
  risk tick, "Applies only after saving.", Cancel / red "Enable", enabled with the tick). Cancel, X and
  Escape untick it; no popup when it only returns to the saved value. Its help names what is left
  out: beta versions, downgrades, battery devices, devices whose last installation failed. Under the first the
  three entities (`sensor.shelly_firmware_manager_updates`, `sensor.shelly_firmware_manager_last_check`,
  `binary_sensor.shelly_firmware_manager_busy`) and "Every Home Assistant user sees them, and Home Assistant records
  their history. Applies without a restart; turning it off removes them."; under the second "The device names then also
  appear in Home Assistant and its history." Help of the second: "Adds the devices with an available update to the
  update sensor: name, installed and available version. Only with “Sensors in Home Assistant”. Off by default".
- **Display, row "Action icons":** button "Choose icons" opens the list "Action icons" (`devices.md`), its right edge
  aligned under the button, also on phones; help "Which icons the Devices tab shows for every device, and in which
  order: in the column “Action” on wide screens, as buttons in the details of a tile on phones. Kept in this browser
  only." The list updates the Settings row and the Devices tab at once.
