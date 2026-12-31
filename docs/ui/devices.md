# UI decisions: Devices tab

Part of `docs/UI_DECISIONS.md` (approved, binding; change only with approval, in the same commit
as the UI change). Read when you change the Devices tab, its action icons, device dialogs or the phone tiles.

## Devices table and phone tiles
- Gen1 AP read-only. Bluetooth only global on/off where supported, else disabled icon
  with explanation. Firmware 2.0+ (`ble` without `enable`, 2026-11-28, mockup
  `ble-automatisch`; colours approved 2026-12-11): "automatic" has no colour of its own –
  icon as "on" while Home Assistant's proxy script runs or the Shelly reported Bluetooth in
  use at the last read (`ble_active`), else as "off"; tooltip "Bluetooth:
  on (automatic)" / "off (automatic)" (+ proxy note), click opens a note (strip with blue
  icon, pill "Automatic", one sentence), no switch. Ignored: own group, yellow "Ignored" label, no install until
  resumed; name, IP, firmware and icons dimmed (70 %), status and "Ignored" at full
  strength (2026-11-22, L3).
- **Narrow windows (issue #20, 3.13.2, 2026-11-29, mockup `3.13.2-geraeteliste`):**
  from 701 px the table keeps the CSS widths of its shown columns plus 220 px for
  "Device" (measured after rendering, `--dev-min`) and scrolls sideways inside its card
  (cards, header and toolbar stay); thin bar in the line colour, visible while there is
  more to scroll (Android, also the HA app, shows only its own bar while swiping);
  on touch screens (`pointer: coarse`) the edge with more table behind it fades out
  over 24 px (`fade-start` / `fade-end` on `.dev-scroll`, set by `devices.js` on scroll,
  resize and every rendering; both in the middle, none while the table fits), the lower
  8 px with the bar stay unmasked (approved 2026-12-11); a new rendering keeps the
  scroll position. Phone tiles below 701 px unchanged.
- **Columns (2026-11-22):** round icon at the right end
  of the toolbar (desktop only); popover like sort and filter: title "Columns", one entry
  per data column with ✓ while shown (a click keeps the popover open), "Reset columns"
  last; blue dot on the icon while the shown columns or their order differ from the
  default. "Reset columns" shows "Host name" while the option "Resolve host names" is on.
- **Sections (3.8.0, mockups `3.8.0/01`, `02`):** one card per section in this order,
  only sections with devices: Updates Available, Recently Updated, Beta Updates, Attention (error, unconfirmed
  installation, no usable address, a certificate to review), Not Checked (never checked, Gen1 skipped while Gen1
  updates are off; status pill "Not checked" for both), Up-To-Date, Asleep, Ignored,
  Removed, then the read-only card "Other Shellys". The server names the section
  (`section`) and keeps a device in the updates, recently updated or beta card while it is checked
  (`shown_section`); the UI only shows it. Card titles in Title Case ("Not Checked"); the header checkbox and
  "Review & install" only in the updates card; the header checkbox is hidden (place
  kept) while the card has no installable device (live test 3.12.0-rc2).
- **Removed (3.8.0, mockup `3.8.0/04`):** yellow "Removed" pill next to the status (like
  "Ignored", which a removed device loses); tooltip also on touch: still reachable →
  "Removed from Home Assistant / the Shelly integration, but still reachable at its last
  address. It is not backed up any more, cannot be ignored and “Install at” is not
  possible. “Check now” only tests whether it still answers." (3.13.3, F10 a, approved
  2026-11-29),
  not reachable → "… and no longer reachable. “Check now” only tests whether it answers
  again.". Row menu group 4: "Remove from list"
  instead of "Ignore device", confirmation "Remove from list?" (Cancel / red Remove).
- **No usable address (3.8.0):** IP column (and the phone tile instead of the IP):
  warning triangle + "No usable address" (warning colour), tooltip with the server's
  text (also on touch); wide screens: the reason below the Shelly name with a small
  triangle – "No address in Home Assistant", "Host name does not resolve", "Address not
  allowed (public IP)", "Address not allowed (Home Assistant itself)".
- **Other Shellys (3.8.0):** card head "Other Shellys · n" + "Display only – no update
  function here"; columns Name, Kind, Model, Firmware, Where to update (left-aligned,
  no actions). Kinds: BLU TRV (BLU behind a gateway), BLU (Bluetooth), Zigbee (ZHA),
  Zigbee2MQTT, MQTT, Matter; "Where to update" per kind (BLU TRV names its gateway).
  Phones: name + kind, model + firmware (bold, right), where to update. Shown under the
  filter "All" (search applies) and "Other Shellys" only.
- "Install update" only for Ready (or a failed installation or a store fallback), not
  ignored, no check running. Red "Install" button next to the status (table and phone
  tiles; on phones the size of the status pill, 26 px).
- **The server decides, the UI shows:** per device the state carries the shown status,
  the section and why an action is not possible now (`install_blocker`, `edit_blocker`,
  `menu_blocker`, `downgrade_blocker`, `plan_blocker`, `probe_blocker`, `bulk_step`;
  app-wide `scan_blocker`, `run_blocker`, `backup_blocker`); the same rule refuses the API call.
  "Install at" is not offered for a device removed from Home Assistant (`plan_blocker`):
  the radio in the installation dialog is greyed out with the reason below the fields,
  the row menu shows the reason as a hint below "Install update"; the API refuses "at"
  with the same text (3.13.3, F2 a, approved 2026-11-29).
  While a device is installed, checked, reloaded, restored or restarted, or its last check
  found another Shelly at its address (`other_shelly`), its action icons,
  the NTP cell, the pencil and Restart are greyed out with "Not available – <reason>" in
  the tooltip; the row menu greys out its entries with the reason below them (an open
  menu is drawn again with each new state, so they become available when the work ends). "Install
  now" of a scheduled installation follows the install rule (only the plan may block).
- **Recently Updated (approved 2026-12-13):** a confirmed installation (also of a beta
  version; not a downgrade, not an intermediate version of a two-step path) moves the device
  to its own card "Recently Updated" right below "Updates Available" (before "Beta Updates"),
  status pill "Updated" and the comparison after the update as before; the card looks like the
  other cards (only the title is new), has no checkboxes and no "Review & install" and is shown
  only while it has devices (server `section` "updated"). An unconfirmed installation stays in
  "Updates available" with the status "Unconfirmed" (no checkbox, same indentation; not after
  a downgrade); a **failed installation** stays there as "Error" **with
  checkbox and Install** (marker `install_failed`, file stays provided; not after a
  failed downgrade, which provides nothing – a store fallback ends with the downgrade);
  the result of a single check of the device or a full check decides afterwards (also for
  "Recently Updated") – while the check runs the device stays in the card (server field `section`; also after a page
  reload); a stored version offered without the update server's answer (store fallback)
  is discarded when that check fails before it asks the server – the device then shows
  the error in Attention (Asleep for a battery device) without Install (3.13.3, F5 a,
  approved 2026-11-29).
- **Activity pills (2026-11-24, mockup `design-modern/H3`, decisions P1–P3):** while the
  check of a device waits for the Shelly update server: "Shelly server …" with spinner,
  blue, yellow 5 s after the page first saw the wait, until error or success. After
  "Restart": "Restarting …" blue with spinner instead of the pills and "Install" until
  the device answers again (at most 2 minutes); then the pills from before, without an
  answer the device shows the error. A full check reaches a restarting device only after
  the restart ended (the row keeps "Restarting …"); its single check is greyed out
  meanwhile like the other row menu entries (3.13.3, F8 a, approved 2026-11-29).
- Phones: "Ignored" and "Checking…" labels 26 px like the status pill. Row menu
  "Downgrade" disabled without a stored older version; while a stored version is offered
  without the answer of the Shelly update server (store fallback) disabled with the menu
  hint "A stored version is offered without the answer of the Shelly update server –
  check the device again first" (server code `store_fallback`), refused by the API by the
  same rule (3.13.3, F4 a, approved 2026-11-29); while the option "Allow
  downgrades" is off the entry is not shown (Gen2+ only; 3.11.1, approved 2026-11-23).
- **Sorting:** sort tool of the toolbar (see "Toolbar") with all sortable columns, also
  hidden ones. Desktop column heads keep sorting and share the state with the sort tool.
  Sort order, hidden columns and column order are kept per browser (localStorage);
  start: device name ascending.
- **Filter (3.8.0, mockup `3.8.0/03`):** popover of the filter icon (see common.md
  "Toolbar"): All, Updates, Recently updated, Beta updates, Scheduled, Attention, Not checked, Up-To-Date,
  Unprotected, Cloud on, Access point on, Debug log on, Unknown, On hold, Asleep,
  Ignored, Removed, Other Shellys – the order of the sections (the security filters
  after Up-To-Date, Asleep directly above Ignored); counts respect the search. A filter shows
  only its section(s); Unprotected keeps the rows in their sections. Tooltips: Recently
  updated ("Devices with a confirmed installation, until their next check"), Attention
  ("Devices with an error, an unconfirmed installation, a certificate to review or no usable address"),
  Not checked, Asleep, Removed ("Devices removed from Home Assistant / the Shelly
  integration"), Other Shellys. "Unprotected" = `auth_enabled` false on the device
  (unknown does not count, see "Security"); filter only, no action. Spelling "Up-To-Date" like the
  status label.
- **Host name column (3.8.0, mockup `3.8.0/05`):** optional column "Host name" (between
  "Last update" and "NTP" in the Columns menu); phones: row "Host name" in the details.
  Shows the host name of the HA entry, else `<device id>.local`, only when it resolves
  ("–" otherwise). Exists only while the option "Resolve host names" is on (off: no
  column, no Columns/Sort entry, no phone row); switching the option on shows the column
  once per browser, the Columns menu can hide it again.
- **Battery devices (2026-11-19, 3.5.0):** battery icon (16 px,
  secondary text colour, tooltip "Battery device: reachable only while it is awake" and
  on a second line "Detected from the device" / "Detected from Home Assistant", 3.8.0)
  right after the HA name in the table and the phone tile head (before the "Gen n"
  label). A battery device that did not answer the last check shows the grey status
  pill "Asleep" (section "Asleep", not "Attention") and its IP dimmed (opacity 0.5). No queue,
  no "Check queued" pill. Tooltip of the "Asleep" pill (2026-11-19): only the wake-up
  hint and "Last contact: <date>" (last successful check, date as elsewhere).
- Gen1 firmware column: version only.
- Gen2+ firmware column (approved 2026-12-02): a build suffix that starts with a letter is cut
  ("1.8.99-rgbcctbulbg3prod4" → "1.8.99"); a pre-release marker stays ("1.5.0-beta1",
  "1.5.0-rc1-x" → "1.5.0-rc1"); other texts stay unchanged. Installed and available version,
  table and phone tile; when a version was cut, the line has the tooltip "Installed: … ·
  Available: …" with the full strings like Gen1. The held version of the hold note is cut the
  same way (its tooltip names it in full). The device details keep the full strings.
- Phone tiles: "Ignored" label wrap and truncated names accepted.

## Action icons

- A disabled icon of a device menu entry shows its reason on a tap on phones (approved 2026-12-31).
- Power-on action = lightning, green if every output is "Restore last state" or "Match
  input" (Gen1 "Restore last mode" or "Switch"; mixed green values stay green), yellow if
  any output has another value (never red; 3.13.1, mockups `3.13.1`, approved
  2026-11-26), "?" unknown; the popup's status strip uses the same colour.
- Lock green = protected and password stored in the app, yellow = protected without
  stored password, else grey.
- **Time of the values (Q4, approved 2026-11-29):** the tooltips of the action icons (not
  of greyed-out "not supported" ones) end with a line "Read: <date time>" (when the
  settings were last read from the device: check, reload, dialog, read-back; a dialog that
  leaves out the cloud connection or the Bluetooth proxy keeps the earlier time, approved
  2026-12-23); a sleeping
  battery device shows "Last known value · read: <date time>". The icons themselves stay
  as they are.
- Access point (MDI "access-point"), actions (link icon) and schedules red while
  active.
- **Websocket debug log** (MDI "bug", Gen2+, `debug_ws`: read from `Shelly.GetConfig`
  `sys.debug.websocket.enable`, written via `Sys.SetConfig` with only that field, read
  back like other settings) grey off, yellow on, "?" unknown, Gen1 greyed out ("no
  websocket debug log").
- Action column: at most 5 icons per row (32 px, gap 2 px), any number of rows; the strip
  is 34 px per icon of a row wide (5 icons: 170 px, column 190 px), fewer than 5 icons make
  the column narrower (at least 100 px for its title and head icon).
- **Action icons (3.15.0, PLAN points 17–19, mockup `3.15.0-native-backup/10`, approved
  2026-12-02):** the list "Action icons" opens from Settings, card "Display", row "Action icons"
  (button "Choose icons", MDI "tune"; 3.16.0, approved 2026-12-19); the column head has no icon and no dot: per entry tick (shown), icon and name, arrows up/down
  (order; tooltip "Move <name> up/down"), "Reset action icons" last; a click keeps the list
  open; kept per
  browser like the columns (not reset by "Reset columns"); the last shown icon cannot be
  unticked ("At least one action icon stays shown.").
  Selectable: the eleven feature icons (default shown, in the order above; HTTPS after
  Password protection, 3.15.5) and the permanent
  row menu entries (default hidden, in menu order): Check for updates, Downgrade (only
  while "Allow downgrades" is on), Device details, Reload device info, Open web UI, NTP
  server, Backups, Default configuration (only while "Manage default configurations" is on;
  MDI "file-cog"), Ignore device (Resume device while ignored, Remove from list for a
  removed device). Their icons are dark without a state colour; Ignore is yellow while the
  device is ignored, Default configuration while one is set. An icon is available exactly when its row menu entry is (one rule,
  `MENU_ACTIONS`); greyed out with the reason in the tooltip otherwise, and greyed out with
  "<name>: not available for this device" where the row menu has no such entry (Downgrade
  on Gen1, Open web UI without address). Not selectable (temporary, row menu only): Install
  update / Install now, Offer update now, Cancel scheduled installation, Comparison after
  update. Phone tiles show the chosen icons in the chosen order as labeled buttons (row menu entries with their name).
- Wide screens (2026-11-17): titles and content of all columns except "Device"
  centred (status cell and action strip too); IP and Firmware with
  `font-variant-numeric: tabular-nums`; IP in the normal font (2026-11-22, U11). Phone
  tiles unchanged.
- Popups opened by an action icon and the notes of greyed-out icons start with a
  **status strip** (32 px tinted icon circle in the action-column colour, feature name,
  state pill On/Off, Protected/Not protected/Unknown, Not available, Not supported,
  Automatic (Bluetooth of firmware 2.0+);
  restart without pill; power-on pill = current value "Restore last state" / "Mixed"; a
  pill too long for the line moves below the name, right-aligned).
  Switch popups (eco, Bluetooth, websocket debug log) ask no question:
  strip + button, the button names the action ("Turn on" / "Turn off"). Restart popup:
  no question, hint "The device will be unavailable for a few seconds.", button
  "Restart" (2026-11-17); after the command the popup closes and the row shows the
  restart (see the activity pills). The password popup keeps its value list under the
  strip.
- **Restart after a setting (live test 3.13.0-rc1, approved 2026-11-25):** when the Shelly
  reports that a saved setting needs a restart, the success message "Saved. The Shelly
  reports that a restart is required …" adds the hint "The device will be unavailable for
  a few seconds." and the buttons "Close" and "Restart now" (red like every restart; it
  closes the message and the row shows the restart; not logged).
- **Access point form (Gen2+, 2026-11-24, mockups `design-modern/H1`, `H2`, decisions
  A1–A7):** strip (pill Off / "On · open" / "On · password"), section "Access point" with
  the tick "Access point on" (shows the current state when the form opens: unticked while
  the access point is off, tick = turn on and set it up – live test 3.13.2,
  2026-11-29; untick = turn off, nothing else is sent); while ticked:
  field "Network name (SSID)" (empty = default name, the device ID; up to 29 characters),
  section "Security" with radios "Protect with a password" (password field below, hint
  "8 to 63 characters. Sent to the Shelly only – this app does not store it.") and "Open – no password" (red
  warning "Open access point." and the tick "I accept the risk of an open access point");
  a running protected access point offers "Keep the current password" (preselected), "Set
  a new password", "Open – no password"; a running open access point has "Open – no
  password" chosen (the state of the device; Save needs the risk tick as for every open
  access point), and Save without a change reads "Nothing changed." (Q1, mockup
  `3.13.3-istzustand/mockup-ap-formular.png`, approved 2026-11-29). "More options": "Range extender" only if the
  device reports it. Hint "Only the access point is changed; …". "Save" stays disabled
  without a password of 8 to 63 characters (the Shelly refuses others; the server checks
  it too, live test 3.13.0-rc1) or the accepted risk; the app checks nothing else, a
  refusal of the Shelly stays in the form with the inputs, as "Device reports: <message>
  (code n)". Two refusals of the form sent alone read differently (approved 2026-11-26):
  an open access point refused by a Shelly that had a password reads "An open access point
  is no longer possible on this Shelly once a password was set – use a password instead
  (device answer: …)"; another refusal with code -103 reads "The Shelly refused these
  access point settings as invalid (device answer: …)".
  The password is never stored or logged; the log names "new password" and only settings
  that change (no "on → on"). Gen1 stays locked (A7).
- Websocket debug popup: explanation, link `<web_url>#/diagnostics` (new tab,
  noopener), warning below firmware 1.0.0.

## Cloud, Bluetooth proxy, offer delay, missing Shellys, installation (3.9.0, mockups `3.9.0`, approved 2026-11-22)
- **Cloud (F13, F14):** tenth icon of the action column after Bluetooth (MDI cloud),
  yellow while on, grey off, "?" unknown; tooltip "Cloud: on – connected to the Shelly
  cloud" / "… – not connected at the moment" / "Cloud: off"; phones: button "Cloud" in the
  details. Popup: status strip (yellow while on), row "Connection" while on, hint text,
  "Turn off" / "Turn on". Filter "Cloud on" after "Unprotected".
- **Bluetooth proxy (F15):** while Home Assistant's script runs on the Shelly
  (`ble_proxy`), the Bluetooth popup shows a yellow box (Home Assistant turns Bluetooth
  on again; switch "Bluetooth scanner mode" off first); "Turn off" stays possible; the
  icon tooltip adds "– used by Home Assistant as Bluetooth proxy".
- **Offer delay (F7, F8):** a held device stays in "Up-To-Date"; below the firmware ID a
  clock line "<version> from <date>" with the tooltip (build date, age, days of the
  option, date). Filter "On hold" after "Cloud on", only while the option is above 0.
  Row menu "Offer update now" after "Install update" (lifts the hold, checks the device).
  Device details: "Available: <version> · on hold until <date>".
- **Device details (F5, F22):** rows "Build date" (offered or held version, date only)
  and "Previous version" ("<version> is stored" / "is not stored", Gen2+; name approved
  2026-11-24).
- **Device health (mockup `3.15.2-zustand`, approved 2026-12-07):** section "Device health"
  in the dialog "Device details" right below the status line, before "Firmware"; only in
  the dialog, not in the expanded phone tile. Values are read live when the dialog opens
  (one request), neither stored nor logged; no automatic re-read.
  Head: title like the other sections; right "Read hh:mm:ss" (11 px, secondary colour) and
  a round 24 px button (MDI "refresh") named and tooltipped "Read again".
  Tiles (surface `--surf`, radius `--radius-s`, icon circle 32 px, phones 28 px; label
  11 px, value 16 px / 600, phones 15 px; sub-line 11 px), in this order, a value the
  device does not report drops its tile:
  1. "Wi-Fi signal" (MDI "wifi"): "−58 dBm", sub-line good / fair / weak (classes of the
     installation dialog). good: circle and sub-line green; fair: neutral; weak (−80 dBm and
     below): yellow circle, value in `--warn-text` with a warning triangle before it, yellow
     sub-line. A device on the cable: no tile.
  2. "Uptime" (MDI "clock"): duration ("12 days 4 h", "1 day 3 h", "3 h 12 min", "4 min"),
     sub-line "since <date time>" (read time minus uptime, computed in the browser, minute
     precision).
  3. "Temperature" (MDI "thermometer"): the reported value with one decimal, °C only; the
     device's own temperature only (no sensor values), the highest of several channels.
     When the device itself reports an overtemperature: red circle, value in `--error-text`
     with a warning triangle before it, no text after it; no threshold of its own.
  4. "Battery" (MDI "battery"): "87 %", only when the device reports it.
  Grid: desktop all tiles in one row of equal width; below 701 px two columns, a single
  last tile spans the full width; the sub-line may wrap there.
  States: reading: spinner and "Reading …", the height of one tile row reserved. Battery
  device asleep: no request, the text "The device is asleep. Its values can be read only
  while it is awake.", "Read again" stays. Not readable: yellow line with a triangle "Not
  readable – <reason>", no log entry. Not reachable at the last check (block "Not
  reachable"): no section, no request. While an installation, check, reload, restore or
  restart runs (or the settings cannot be read: `edit_blocker`): no request, "Not available
  – <reason>" with the texts of the greyed-out settings controls.
- **Shellys not listed (F10, F11):** line "N of M Shellys listed · Why are K missing?"
  (link style) only while at least one is missing: right in the toolbar before
  "Columns" on wide screens, above the first card on phones; opens the dialog "Shellys
  not listed" (intro, section "Not listed · K" with name, model, yellow reason tag and
  what to do; section "Still missing?").
- **Installation dialog (F4, F6, F12):** section "Before installing" after "Firmware" as a
  check list (green check / yellow "!"): "Previous version" (Gen2+) and "Wi-Fi signal" (read when
  the dialog opens, "Reading …"; −80 dBm and below weak; devices on the cable: no line;
  not readable: yellow line "Wi-Fi signal: unknown", a finding, approved 2026-11-22). Several devices: only the findings per device, else one line
  "every device". Row "Build date" (date · age) in the section "Firmware" (one device).
  First line "Download server" (3.14.0, approved 2026-12-01): green check "This Shelly
  loaded from the server on <YYYY-MM-DD HH:MM>." after a complete download of this device's
  file during its installation (`served_ok`), else "Another Shelly loaded from the server on
  <date>." (several devices: "A Shelly loaded …") after the newest complete download of any
  Shelly (`last_download`); both only with the current download base URL and host port. A
  download older than a failed connection test does not count (the yellow "failed" line shows). Without one:
  yellow "The connection was not tested yet. …" / "The last connection test failed. …", none
  after a passed connection test. Button "Test now" on every variant; no line while no
  device can run the test or the download base URL has an issue. "Test now" opens the
  connection test with the dialog's device preselected in "Test device" (still changeable)
  while it can run the test (`test_devices`); several devices, or one that cannot run it,
  keep "Automatic" (approved 2026-12-02).
  Only this line counts complete downloads (approved 2026-12-01): the row "Test connection"
  in the Settings tab and step "Test the connection" of "Getting started" show the
  connection test only, and opening the dialog starts no test and sends nothing. The text
  of "Details for a bug ticket" names the connection test only, also after a complete
  download (approved 2026-12-02; its last log lines show the installation).
  After a failed installation: section "Last attempt" with the reason, pre-ticked
  "Restart the device first" and the button "Restart & install". An update command the
  Gen2+ Shelly refuses with code -109 and the message "Not committed" (e.g. right after a
  downgrade; update and downgrade) is answered by the app itself: it restarts the Shelly
  once (step "restart"; not when this installation already restarted it), waits up to
  2 minutes for it (else nothing is installed) and sends the command once more; a second
  refusal is a failed installation. A second "Not committed" of an installation reads "The
  Shelly must restart before the next update – use Restart & install" (the next dialog
  offers Restart & install at once, without a second plain attempt; approved 2026-12-04);
  a downgrade keeps the device's answer.
- **Backups (3.11.0, mockups `3.11.0-backups`, approved 2026-11-22):** row menu group 3:
  "Backups" last, after "Device password" (F15). Device details: section "Backups" (Last
  backup, Stored, small button "Show backups"). Dialog "Backups" of a device: name, model,
  pill "n of N stored", its backups (rows as in the Backups tab, see `backups.md`),
  "Import backup" / "Close" / blue "Back up now". Installation and downgrade dialog: check
  line "Backup" in "Before installing" while "Back up before every installation" is on; a
  failed backup stops the installation with the reason, also for "Install at" (F6).
- **Imported files (F18, F21):** source "Firmware store (imported file)" (table: "Import");
  offered only while Shelly cannot be asked: yellow box (unconfirmed origin, no server;
  Gen1 text without the intermediate-version sentence) and the checkbox "I accept the risk
  of installing a file that Shelly has not confirmed". Downgrade to an imported file: box in
  the dialog and the last confirmation, its checkbox also names the unconfirmed file.

## Device settings dialog
- Every change is read back; a value the device accepted but did not apply → warning
  dialog naming the settings, activity log entry failed, `not_applied` in the API
  answer.
- Gen1 power-on labels as in the Gen1 web interface ("Restore last mode", "Switch"),
  Gen2+ "Restore last state", "Match input". These values come from the Shelly and stay
  English in every language, as on the device (choices, pill, action column; live test
  rc4, 2026-11-23); "Mixed" and the dialog texts are translated.

## Phone tiles (mockups approved 2026-11-12, T1 of 2026-11-19 in 3.5.0)
- Compact tile (design E4, approved 2026-11-24): line 1 checkbox, name (600, 15 px)
  with the "Gen n" label (omitted while the generation is unknown) and ⋮, no divider
  line; line 2 Shelly name + pencil (lighter) left, IP right (grey, no underline, not
  monospace, ↗, link to the web UI); line 3 firmware left, status pill + Install right
  (26 px); then "Details" as tonal button (28 px, full content width, centred text +
  chevron down/up). The tile has no line (card background on the tinted card, radius
  16 px, 6 px apart), 8 px padding top and bottom; feature buttons tonal, 36 px with
  natural width and every row (incl. the last) stretched to the full width, detail list
  right-aligned with lines; ⋮ and the pencil keep their 44 px touch target. "Review &
  install" stands right-aligned on its own line above the card title.
- Firmware ID only in the details; Ignored label at the status.
- Check entries (2026-11-19): ignored devices of a full check counted in the summary
  ("…, n ignored") and listed after the findings as "<name>: ignored – not checked" in
  the normal text colour (also inside an error entry); no influence on the severity.
- Phone log tile: user top right; one arrow only (none beside the user name when
  opened, the name keeps its place); no expansion when the details only repeat the
  summary (2026-11-19).

## Beta and scheduled installations (3.10.0, mockups `3.10.0`, approved 2026-11-22)
- **Beta:** section "Beta Updates" after "Updates Available" with its own
  select-all and "Review & install"; violet "Beta" tag beside the firmware ID; filter "Beta
  updates"; dialog "Install beta update?" with "(beta)" after the target version, the
  yellow beta box and the tick (button disabled until ticked).
- **Scheduled installation (F5):** blue pill "Scheduled" in place of "Ready",
  clock line "Install at <date time>" under the version, no checkbox and no "Install";
  row menu group 1 adds "Install now" and "Cancel scheduled installation"; filter
  "Scheduled"; row "Scheduled" in the device details.
- **Downgrade while scheduled (review 3.10.0, F5 a, approved 2026-11-22):** row menu
  "Downgrade" disabled with the menu hint "Cancel the scheduled installation first" (same
  rule as "Install").
- **Downgrade warning (3.11.1, mockups `3.11.1-downgrade`, approved 2026-11-23):** red box
  (`warnbox danger`) with the text "Downgrade at your own risk. …" (two bold parts: the
  first sentence and "brick the Shelly") in every downgrade dialog: step 1 of the row
  menu (version list) and step 2 (installation dialog) as last element, the Firmware-tab
  dialog, the confirmation and the popup of the option. Steps 1 and 2 (and the
  Firmware-tab dialog) keep the blue "Continue"; the confirmation (last step of both ways)
  has the tick "I understand the risk" (imported file: "… and that the Shelly update
  server has not confirmed this file") and the red "Downgrade", enabled only after the
  tick.
- **Popup "Allow downgrades?" (3.11.1, approved 2026-11-23):** ticking the option in the
  Settings tab opens it (history icon): the red warning, the tick "I understand the
  risk", the line "Applies only after saving."; Cancel and red "Enable" (enabled only
  after the tick). Cancel, the X and Escape take the tick back; "Enable" keeps it (saved
  with "Save settings"). Unticking needs no popup.
- **Running downgrade (review 3.10.0, F1 a, approved 2026-11-22):** the device stays in the
  section it had before (usually "Up-To-Date"; "Updates available" too, until the result
  of the next check, live test 3.12.0-rc2); Firmware column "installed → target" with
  the tag "Downgrade" beside the firmware ID; status pill "Downgrading n %".

## Diagnosis and overview (3.12.0, mockups `3.12.0-ui`, approved 2026-11-24)
- **Getting started (D3, 3 a, 4 a):** card above the device list, only on a fresh
  installation (state `getting_started`); steps in this order: "Set the download address"
  (Open settings), "Start the first check" (Check now), "Test the connection" (Test now).
  Ticked step: green check and its result ("http://…", "n Shellys found · m updates",
  "Reachable · tested with <device>"); only the next open step has a blue button, later ones
  are disabled; tag "n of 3 done". After three ticks the card stays with "Hide" (it never
  comes back) and the line "Everything is set up. Updates are installed only after your
  approval." The yellow notice bar stays as before. Phones: steps below each other.
- **Security (C5, 9 a; rc2 changes approved 2026-11-24):** narrow strip "Security" above the
  cards (below "Getting started"): counters Unprotected (lock), Cloud, Access point, Debug log
  (short names; the filter entries keep "Cloud on", "Access point on", "Debug log on"), each
  only while above 0 (an active filter keeps its tile). A device whose security state is not
  known counts in none of them (nor in their filters) but in the last tile "Unknown" ("!"
  icon, same style; filter entry "Unknown" after "Debug log on"; Q3, mockup
  `3.13.3-istzustand/mockup-security-streifen.png`, approved 2026-11-29): never read (no
  `settings_at` and no protection state), settings not readable (`settings_error`), not
  reachable at its last check (`unreachable`), a sleeping battery device, or an ignored
  device (never checked, it keeps its old values; it stays in the filter "Ignored"), and a
  Shelly reached over HTTPS whose certificate is not trusted yet or changed, or with HTTPS
  switched off (3.14.0); tooltip
  "Devices whose security state is not known: never read, settings not readable at the last
  check, not reachable, certificate not trusted, asleep or ignored (never checked)." (F7 a,
  approved 2026-11-29; certificate 2026-11-30); all 0, "Unknown"
  too: one green check tile "No findings". Phones (≤ 700 px): symbol and number only, the name in
  the tooltip (variant A). A click sets the filter, a second click
  clears it (tile marked while active). Filter entries "Access point on" and "Debug log on"
  after "Cloud on".
- **Area (C1, 7 a, 8 c):** column "Area" after "Device" while at least one device has an
  area of Home Assistant (else no column, no Columns/Sort entry); hideable via Columns;
  "–" without area, sorted last; phones: first row "Area" of the details. Own filter tool
  beside the filter icon (MDI `texture-box`, the area icon of Home Assistant): "All areas",
  every area, "Without area", each with its count, several at once, dot while set, kept for
  the page only. Search finds the area.
- **Not reachable (A2):** device details of a device that did not answer its last check
  (not a sleeping battery device): message "Not reachable", the text "The device did not
  answer. Home Assistant may still show it as available.", "Common causes" (battery device
  asleep, another network, outdated address, and since 3.14.0 (F7, approved 2026-11-29) a
  fourth line, always shown: "The router blocks pings (ICMP) or isolates Wi-Fi clients:
  since firmware 1.7.1 a Shelly pings its gateway and drops off Wi-Fi when it gets no
  answer.") and "Try again" (restart icon) with the hint "Checks the address, port {port}
  and the answer time. No automatic new attempt." (the port of the device: 443 over HTTPS,
  else the port of its web UI link, 80 by default); its result
  as check lines Address / Port / Device with times ("not tested" after a failed step).
  **New address (approved 2026-12-13):** when Home Assistant names a new address and
  the device answers there, "Try again" starts the single check of the device (it takes over
  the new address): extra line Check "New address – check started" (green; the list refreshes
  like after "Check for updates"), or, when the check cannot start now (full check, other work
  on the device …), Check "Not available – <reason>" (yellow, server text).
  "Try again" is greyed out with "Not available – <reason>" while work runs on the device
  (`probe_blocker` = `device_busy`: installation, check, reload, restore, restart); an open
  dialog follows the state (F9 a, approved 2026-11-29).
- **Details for a bug ticket (A3, 10):** button bottom left in the device details; dialog
  (copy icon) with intro, the masked text (monospace box; English, plus language and
  browser), hint "Please read it before pasting …", Close / blue "Copy text".
- **Comparison after update (B3, 5 a, 6 b; rc2 2026-11-24; removed fields 2026-11-26):** while a device shows "Updated"
  and the comparison found changed values or stopped scripts: yellow link line "n settings
  changed" (or "n scripts stopped") under the firmware until "Seen"; row menu "Comparison
  after update" after "Device details" as long as the comparison exists (until the next check
  of the device; the check after an intermediate version keeps it). Dialog buttons: Close /
  blue "Seen" while the line is shown (removes it), else Close only. Dialog (backup icon): Device, Update a → b, Compared with "Backup “Before
  update” · <time>"; section Result (check lines Settings, Scripts, New fields, Removed fields);
  "Changed · n" table (Setting, Before the update, Now); "New with the firmware · n" collapsed
  ("Show fields", Setting, Default value); "Removed with the firmware · n" collapsed ("Show
  fields", Setting, Before the update; old values plain grey, not blue like new values); hint
  "Not compared: counters that change with every update (sys.cfg_rev)." (Gen2+). No "Restore
  backup" button.
- **Removed fields (2026-11-26, mockup `fw6-backup-vergleich`):** a field of the backup the device
  no longer reports while it still reports its component (Gen1: its channel or /settings) was
  removed by the firmware (e.g. ble · enable): green check line "Removed fields – n settings no
  longer exist in this firmware." (1: "1 setting no longer exists in this firmware.") and the
  section above. Not a change: no yellow line, no "Seen", log entry not a warning. A component
  that is no longer reported at all still counts as changed (Now "–").
- **CSV (C3, 10 a):** download icon in the toolbar before Columns (wide screens only) saves
  the shown list at once (search, filter, area filter, sort order): Name, Shelly name, Area,
  Model, Generation, IP, Firmware, Available, Status, Last check; semicolon, UTF-8. Status
  and its sorting use the pill text (a certificate to review: "Trust certificate" /
  "Certificate changed" / "HTTPS switched off").
- **Empty times (T7, 11 a):** "Last update" and "Last backup" without a value show "never".

## Running installation and weak Wi-Fi (3.13.1, mockups `3.13.1`, approved 2026-11-26)
- **Status pill (F3.9–F3.11, variant A):** a running installation names its step: "Queued"
  (blue, no spinner, waiting for a free slot), then with spinner "Backup …", "Restarting …"
  (Restart & install), "Waiting for device …" (check before the update command), "Installing"
  / "Installing n %" (a downgrade "Downgrading n %"), "Restarting …" (after the update),
  "Verifying …". Blue while it runs, yellow while the step takes longer than usual (the
  pre-check also from its second attempt). No step counter in the pill.
- **Tooltip (desktop) / device details (phones, tap on the pill):** "Step n of 6: <step>",
  "Running for n s (usually under n s)" or, when late, "No answer / No progress for n s –
  longer than expected (usually under n s)" (other steps "Takes n s – …"), when late the
  limit ("Attempt n of 5 · the app gives up after n s" / "The app gives up after n s"),
  "Wi-Fi signal at the start: −84 dBm (weak)" when read, "Installed: …", "Target: …".
  Pills and tooltip texts are translated (F3.12); log texts stay English.
- **Log (F3.2–F3.4):** the line of an installation started with Restart & install reads
  "Restarted by the app before the installation (Restart & install)"; a restart the app sent
  because the Shelly reported a pending restart (log field `restart_required`) reads
  "Restarted by the app before the installation (the Shelly reported that a restart is
  required)"; a restart the app sent because the Shelly refused the update command with
  "Not committed" (log field `not_committed`, on success and on error) reads "Restarted by
  the app before the installation (the Shelly had not committed its firmware)"; a confirmed
  installation with lost connections stays green with the line "Connection to the Shelly
  lost n times while waiting – tried again (weak Wi-Fi: −n dBm)".
- **Two-step update (2026-11-26, mockup `fw1-zwei-schritt-update`):** a Gen2+ Shelly that
  comes back on its old version while a second pass is expected installs the update again
  by itself. The pill reads "Installing again …" (no percentage), blue, yellow after the usual
  150 s; once the Shelly downloads the file again, yellow after 120 s and the app gives up
  after 300 s. "Restarting …" while it does not answer; "Installing again …" again when it
  answers on its old version without a restart (running time: a lost connection). The
  tooltip / details start with "Step 4 of 6: the Shelly installs the update a second time
  (two-step update)" (the counter goes back from 6 to 4), the time line, then "Two-step
  update: the Shelly restarted on <version> and installs the update again. Do not switch it
  off.", "Installed: …", "Target: …". No second pass within 180 s, or no target version
  within 300 s after the new download: red "Error" with "Install" for the retry. Without the
  device connection (polling) the same steps, colours and times apply; the result there is
  "Unconfirmed" (check the device, then install). Log line of a confirmed one: "Installed in
  two steps (the Shelly reorganised its memory)".
- **Access point password (F4.1):** hint "8 to 63 characters, letters without umlauts or
  accents, digits and common symbols only. Sent to the Shelly only – …"; a character
  outside printable ASCII is named at once below the field ("The password contains a
  character the Shelly cannot use: ä", red) and Save stays disabled.

## HTTPS certificates (3.14.0, mockups `3.14.0-https`, approved 2026-11-29/30)
- **Status pill, variant C (pulsing, 2026-11-30):** a Shelly reached over HTTPS whose
  certificate needs a review shows one pill as the button, in the status cell and in the
  head of the device details: lock icon, yellow (warning tone) "Trust certificate" (not
  trusted yet) or red (error tone) "Certificate changed"; a click opens the matching dialog;
  tooltip = the status text plus "Click to review"; no Install button next to it (the
  server blocks the installation, reason `certificate`: "The certificate of the Shelly needs
  your review"); section Attention. A ring in the pill's tone (box-shadow, 5 px) pulses
  every 1.6 s; the phase follows the clock (negative `animation-delay`), so a new rendering
  does not restart it; no animation under `prefers-reduced-motion: reduce`. The ring stays
  inside the cell padding (not clipped by the scrolling table or the card). Status column
  175 px in every language (one line for "Certificate changed"); a longer translation
  wraps inside the pill. Phones: the pill right-aligned on the version line; the HA name of
  a tile may use the space above the status (no cut name beside a wide pill). Third variant
  (2026-12-01): red "HTTPS switched off" with an exclamation mark instead of the lock for a
  Shelly reached over HTTPS (trusted or not trusted yet; 2026-12-02) that refuses HTTPS
  while the same device answers over plain HTTP (cert state
  `https_off`); the installation blocker then reads "HTTPS is switched off on the Shelly –
  decide on its own in the device's status".
- **Dialogs (zertifikat-dialoge.png):** each reads the certificate from the Shelly first
  ("Reading the certificate from the Shelly …"; a closed dialog stays closed). "Trust this
  certificate?" (lock): text "“<name>” (<model>) only accepts encrypted connections
  (HTTPS). …", section Certificate (Device "name · IP", Issued by, Valid "a to b",
  SHA-256), hint on comparing the fingerprint in the browser, optional tick "I have
  compared the fingerprint with the Shelly (optional but recommended)", Cancel / blue
  "Trust certificate". "Certificate changed" (red "!"): red X message, section "Trusted
  since <date>" (SHA-256), section "Presented now" (Valid, SHA-256), red box "Expected after
  a factory reset …", required tick "I know why the certificate changed", Close / red
  "Trust new certificate" (disabled until ticked). A device that presents its trusted
  certificate again gets a success message instead, and the server checks it (its error
  status clears). After trusting: toast "<name>: certificate trusted"; the server checks
  the device.
- **Back to HTTP (2026-12-01):** "HTTPS switched off" opens "Back to HTTP?" at once (red "!";
  nothing is read over HTTPS first; same shape as "Certificate changed"): red X message
  "“<name>” refuses HTTPS, but the same Shelly answers over plain HTTP at <IP>. Nothing is
  checked, installed or backed up until you decide.", section "Trusted since <date>"
  (SHA-256 of the pin; pinned device only), red box "Expected after a factory reset or when HTTPS was switched
  off on the Shelly. If you did neither, someone may be tampering with your network.", hint
  "Back to HTTP drops the trusted certificate; the app then reaches the Shelly over HTTP and
  checks it." (pinned device only; 2026-12-02: a device whose certificate was never
  trusted can switch HTTPS off too), required tick "I understand that the password of this Shelly is then sent
  unencrypted in my network", Close / red "Back to HTTP" (disabled until ticked). The server
  takes the evidence again (refusals translated); after it: toast "<name>: back to HTTP",
  the server checks the device. Never part of "Trust n certificates?". Log entry (kind
  Device): "<name>: back to HTTP – HTTPS is switched off on the Shelly, its certificate is no
  longer trusted".
- **Trust several (F4):** "Trust n certificates?" (lock) lists every device whose
  certificate is not trusted yet (not ignored, not removed) from the state (`cert.seen`;
  the server reads each one again): table Device | IP | SHA-256 (start … end)
  ("4A:9C:E1:07…0B:CE"; phones keep the table and wrap the cells), hint "Each device is
  pinned to …", required tick "I trust these n certificates", Cancel / blue "Trust all n";
  result per device like the passwords of several devices (server texts translated).
  Devices without a certificate read yet are counted below the table and not sent; a
  changed certificate is never part of it.
- **Hint line:** while at least one certificate is not trusted yet (not ignored, not
  removed), a line above the device cards on every width (below the strip "Security"):
  lock, "1 Shelly needs its certificate trusted" / "n Shellys need their certificates
  trusted", link text "Review" at the right; warning tint. One device: its trust dialog;
  several: "Trust n certificates?". Own red line (error tint, exclamation mark) while at
  least one Shelly switched HTTPS off (not ignored, not removed), above the trust line: "1
  Shelly no longer answers over HTTPS" / "n Shellys no longer answer over HTTPS", "Review";
  one device: "Back to HTTP?", several: the filter Attention (each one is decided on its own).
- **Device details:** the own section "HTTPS certificate" (3.15.5, below) replaces the row
  "Certificate" of section Device. The IP link, "Open web UI" and the Diagnostics link accept
  `https://`.

## HTTPS certificate of a Shelly (3.15.5, mockups `3.15.5`, approved 2026-12-13)
- **Section "HTTPS certificate"** in the device details dialog after "Device" (phones too:
  only in the "Device details" dialog; the tile details show no certificate rows), buttons
  below like "Backups". Rows: Status (http: "None – the Shelly is reached
  over HTTP"; https: the text of the former row, "Trusted since <date>", "Not trusted yet",
  "Changed" or "HTTPS switched off"), Origin ("Created by this app" / "Factory certificate
  (Shelly)" / the issuer for another one; row hidden when unknown, e.g. a pin of an older
  version), SHA-256 (pinned fingerprint, monospace, wraps).
- **Buttons** by the state field `cert_offer`: http device (Gen2+, firmware 2.0+, no battery
  device) "Set up HTTPS certificate"; trusted https device "Replace certificate" and "Remove
  certificate"; untrusted, changed, HTTPS switched off or no offer: no button. While the
  server names a blocker (`cert_blocker`) the buttons are disabled with it as tooltip.
- **Three dialogs** (set up, replace, remove), lock icon (remove: red trash icon), two steps:
  step 1 explanation and blue "Continue" (Cancel); step 2 warning, REQUIRED tick, red button,
  "Back" returns to step 1. Ticks: "I understand that the key is sent unencrypted once" (set
  up), "Replace the existing certificate", "Remove the certificate and no longer trust it".
- **Set up, step 1:** only for a device with `https_unused` (HTTPS on on the Shelly, reached
  over HTTP) first a yellow hint "HTTPS is already on on this Shelly. Setting up replaces its
  present certificate with one created by the app." (no blocker, no tick; approved 2026-12-13);
  yellow hint that the private key travels once unencrypted over HTTP;
  table "New certificate" (Device, Type "Self-signed, EC P-256", Issued for "IP address <ip>",
  Valid "10 years"). **Replace:** no plaintext hint (sent over the pinned connection); a
  factory certificate (`cert.origin` "factory") adds a yellow warning that browsers, apps
  and other Shellys stop trusting it and that "Remove certificate" brings it back.
- **Remove, step 1:** section "Afterwards" with both outcomes: Shelly with a factory
  certificate (it presents it again, reviewed in "Trust this certificate?"; the old pin is
  dropped; "Until you trust it, nothing is checked, installed or backed up.") and without ("HTTPS is off; the app reaches the Shelly over HTTP again." – the tick
  of the removal confirms the way back to HTTP; the sentence "The password of the Shelly then
  travels unencrypted in your network." only while the device has a password: `password_set`
  or `auth_enabled`; approved 2026-12-13). A factory certificate adds a
  yellow warning: removing probably changes nothing, costs a restart and a new review.
- **Progress dialog:** set up and replace: four steps "Create key and certificate" (in this
  app, in memory only), "Send both to the Shelly" (over HTTP / HTTPS to <ip>), "Restart the
  Shelly", "Read the certificate over HTTPS and compare it" (trusted only if it is the one
  just created), driven by `cert_job.step`. A removal shows two steps: "Remove the
  certificate from the Shelly" (over HTTPS to <ip>) and "Restart the Shelly" ("Then read what
  it presents: its factory certificate or plain HTTP"; the server's step "verify", if sent,
  stays on this line). Closable ("Close", X, Escape) at any time, also before the state names
  the job: the browser tab remembers the job it started by the device ID (session storage),
  the job goes on and a toast reports the end (ok or error), then the job is closed. A reload
  of that tab while the job is listed in `cert_job` opens the progress again (or the result,
  once finished) as soon as no other dialog is open; after a closed dialog the reload still
  shows the toast. Other browsers and tabs show nothing; the device row updates as usual
  and a finished job stays in the state until it is closed or the next job starts.
  **Result:** check mark, Device, Valid, SHA-256; closing a finished result sends
  `certificate/close`.
- **Error dialogs** (`cert_job.error`, mockup rows 9/10): the device first ("“<name>”:
  <server text>"), then a hint per kind: set up – different certificate: "Remove the
  certificate in the web UI of the Shelly … or try again", no answer over HTTPS: "Check the
  Shelly, then use “Check for updates” …"; replace – different certificate: "The Shelly now
  presents another certificate; review it in its status (“Certificate changed”)", no answer:
  "… if it presents the new certificate, review it in its status (“Certificate changed”)";
  remove – no answer: the removed certificate is no longer trusted, the status asks once the
  Shelly answers. A refusal by the Shelly has no hint.
- **Remove result:** progress, then the result. Factory certificate back: blue button to the
  existing dialog "Review certificate". HTTPS off and the same device over HTTP (`cert_job.after`
  "http"): the server went straight back to HTTP – green "Certificate removed. HTTPS is now off
  on “<name>”; the app reaches the Shelly over plain HTTP at <ip> again.", Close only, no
  "Back to HTTP", no "HTTPS switched off" pill or hint line (approved 2026-12-13); only a
  device that still shows "HTTPS switched off" (it moved meanwhile) keeps the blue "Back to
  HTTP". **Result of set up / replace:** two hints below the fingerprint: "The Shelly keeps HTTP
  on: Home Assistant keeps using HTTP, only this app uses HTTPS with the trusted certificate."
  and "Tip: “Reconfigure” the Shelly integration with port 443 and “Verify SSL certificate” off
  – encrypted, no certificate check." (approved 2026-12-13). Log entries `certificate_created` / `certificate_removed` render like
  `certificate_trusted`.

- **Action icon and row menu entry "HTTPS" (approved 2026-12-13):** feature icon MDI
  "certificate" (the lock belongs to the password) after Password protection; row menu entry
  "HTTPS" in group 3 after "Device password" (always enabled). Colour from `cert`,
  `https_unused` and `cert_offer`: green = reached over HTTPS with a trusted certificate (the app uses it);
  yellow = reached over HTTPS, certificate not trusted yet, changed or HTTPS switched off;
  yellow = "unused": no `cert`, but `https_unused` (HTTPS is on on the Shelly, the app reaches
  it over HTTP) and "Set up HTTPS certificate" offered (`cert_offer` setup; approved 2026-12-13);
  neutral (dark/white like the row menu icons) = HTTP, "Set up HTTPS certificate" offered
  (`cert_offer` setup); greyed out = not available (HTTP without that offer, also with `https_unused`; reason in the
  tooltip and popup: Gen1, battery device, removed, ignored, no usable address, another Shelly
  at the address, firmware version not known yet ("the firmware version is not known yet –
  check the Shelly first"), else "needs a Shelly of Gen2 or later with firmware 2.0 or later").
  Tooltip / accessible name per state ("HTTPS: on – used by the app, certificate trusted",
  "HTTPS: on – the certificate is not trusted yet, …", "… changed, …", "HTTPS: switched off on
  the Shelly – …", "HTTPS: on on the Shelly – not used by the app, it is reached over HTTP",
  "HTTPS: not set up – the Shelly is reached over HTTP", "HTTPS: not available
  – <reason>"). Icon and entry open the popup "HTTPS – <name>": status strip (good "Trusted",
  warn "Not used", neutral "Not set up", off "Not available"; a certificate to review shows its status pill as
  the strip pill, a button to its review dialog), the reason while not available, then only
  the section "HTTPS certificate" (same renderer and buttons as in the device details), Close.
  "Not used" keeps the offer "Set up HTTPS certificate" (`cert_offer` setup).

## Default configuration (3.15.0, PLAN.md points 12–16, mockups `3.15.0-native-backup/7`–`9`, `11`)
- **Marker:** yellow pill "Default config" next to the status (like "Ignored", phones 26 px)
  while the device reports a default configuration – shown whether "Manage default
  configurations" is on or not. Tooltip: "Default configuration set on <date time>." and "A
  factory reset restores that setup instead of emptying the device."; with the option on the
  pill is a button (opens the dialog) and the tooltip adds "Click to replace or remove it".
- **Device details:** row "Default configuration" in section Device: "Set on <date time>" or
  "Not set" (none while unknown or not supported), independent of the option.
- **Row menu:** "Default configuration" in group 3 after "Backups", only while the option is on
  and only for devices that can keep one (listed in Home Assistant); greyed out with the reason
  while the device is busy (installation, check, reload, restore, restart incl. device backup,
  a run of "Back up now", a schedule run, a certificate to review): the reason as a hint below
  the entry, unless the common hint of the menu (full check or work on the device) names one.
  Also a selectable action icon (see Action icons). A device that can no longer keep one (its
  firmware dropped it) while its password is stored here keeps the entry, greyed out with "Not
  available – not supported by this device" (approved 2026-12-23); without a stored password it
  has no entry.
- **Dialog "Default configuration"** (title icon file-cog, yellow): status strip (Set yellow /
  Not set), explanation, section Device (Device, Default configuration, "Space on the device"
  = "up to <max_size>"), section "Set the current setup as default" or "Replace with the
  current setup" (whole setup, no choice), password: new twice ("New password for the default
  configuration", "Repeat the password"), its password ("Password of the default
  configuration") or, while stored, the row "Password: Stored in this app · used
  automatically" with the small button "Enter the password instead" (shows the field; a typed
  password wins and is stored after success); hint whether this app stores it and "Password lost: only a reset to the true
  factory settings on the device itself removes the default configuration. How this reset works
  depends on the model – see its manual, for example holding the button for 30 seconds."
  (13a, approved 2026-12-31); yellow box (restart now, outputs follow the power-on
  action; factory reset keeps the setup incl. Wi-Fi access data, remove it before passing the
  device on); required tick; buttons "Remove …" (left, only while set), Cancel, blue "Set as
  default" / "Replace" (enabled with the tick and the password; different passwords: error line
  in the dialog). While the status is not known (not read yet, or unknown after a failed
  restart) only the message "The status of the default configuration is not known yet – check
  first" (no "Not set" with a new password; 3.15.0-rc1 findings A6); while the device cannot
  keep one only "This Shelly cannot keep a default configuration" (safety net: the entry is
  greyed out then). Passwords follow the rule of
  the device passwords (A8): 1–128 characters, no control characters, "No password entered." /
  "The passwords do not match." as error line.
- **Progress and result:** device name, check list "Requested from the device" ("Password
  accepted, the setup fits"), "Restart" ("Waiting for the device …", then "Back after <n> s"),
  "Default configuration stored" ("Confirmed by the device: set on <date time>"); result green
  "<name> now has a default configuration. A factory reset restores today's setup." with the
  hint where the password is kept. Too big: red message with the device's numbers ("the setup
  needs <n>, the default configuration may take up to <m>"), "Nothing was changed and the
  device was not restarted. Scripts usually take the most space …". Other errors (e.g. a wrong
  password): red message with the device's text. Failed from the restart on (A9): hint "The
  device is checked again in 10 seconds; its status then shows whether the default configuration
  was stored." – the device shows "waiting" meanwhile, then it is checked (status read again);
  a scheduled check due meanwhile waits for that check instead of being cancelled.
  Close forgets the result. Closed while it runs (or the page loaded anew): the job goes on and
  its result opens by itself once it finished and no other dialog is open – only in the browser
  that started it (A11: random ID of the browser, kept in its local storage, sent with the
  start); other browsers show nothing, the device row updates as usual.
- **"Remove default configuration?":** status strip, "<name> keeps running as it is, no restart.
  After the next factory reset the device is empty again.", password field (or the stored row
  with "Enter the password instead"),
  the 30-second hint; Cancel (back to the dialog) / red "Remove". No restart.

## One setting on multiple devices (3.16.0, mockups `3.16.0` sheets 1-10, approved 2026-12-19)
- **Entry from a popup:** a small button in the content of the popup of NTP server, Eco mode, Cloud,
  Bluetooth, Websocket debug log (switch popups: "Turn off on multiple devices" / "Turn on on multiple devices"
  by the new value; NTP dialog: "Set on multiple devices") and the access point form (always "turn off"). The
  button row of the popup is unchanged. It opens the dialog "Device settings" with setting and value preset
  (still changeable); see `settings.md` for the dialog.
- **Result "Device settings – result" (title icon tune):** line "<setting> → <value>", a counter, per device one
  line: "Saved and read back", "Saved and read back · restart required to apply", "<error> – nothing
  changed" (red), "Skipped: <reason>". Yellow box naming the devices that report a required restart; red
  "Restart now" restarts exactly these without a question (parallel `/restart`), closes the dialog and shows the
  toast "Restart sent to n devices" (warning toast "n devices could not be restarted"); when both happen, one
  warning toast joins them: "Restart sent to n devices · n devices could not be restarted" (approved 2026-12-19).
- **Log:** kind "Setting", line "Multiple devices · <setting>: <value> · n devices · x changed · y failed ·
  z skipped"; it opens to one line per device ("off → on · restart required", "failed – …", "skipped – …");
  colour = worst result (red only when nothing changed and something failed). Phone tile: "<setting>: <value> ·
  n devices", then the result.
- **HTTPS certificate on multiple devices (1a):** choice "HTTPS certificate" in the same dialog: explanation,
  list "Gen n · ip · HTTP" with "→ set up certificate" (or "→ set up – replaces its present certificate"),
  not possible: already HTTPS, Gen1, battery device, firmware older than 2.0, asleep, not reachable or an error at
  the last check (approved 2026-12-19), busy. Yellow box (each key sent
  unencrypted once to its Shelly, never stored; restarts one after the other) and a hint; "Continue" opens
  "Set up HTTPS certificates?" (lock) with the required tick "I understand that each key is sent unencrypted
  once", red "Set up on n devices" and "Back". Progress "Setting up certificates … device x of n" with a bar,
  rows Done / running device with the four steps / Next; closable, the work goes on (toast at the end when
  closed: "Set up HTTPS certificates – result: x done · y failed · z skipped", warning toast when one failed;
  approved 2026-12-19). Result "Set up HTTPS certificates – result": per device "Answers over HTTPS · certificate trusted ·
  <SHA-256>" or the error; after an error behind the upload "Certificate sent: SHA-256 …".
- **Failed set up or replace of one device (5.2):** below the failure the section "Certificate sent to the Shelly"
  (Device, Valid, SHA-256) with a hint, only if the certificate was already sent.
