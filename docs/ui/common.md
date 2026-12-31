# UI decisions: dialogs, toolbar, tooltips

Part of `docs/UI_DECISIONS.md` (approved, binding; change only with approval, in the same commit
as the UI change). Read when you change a dialog, the toolbar, card heads or tooltips (all tabs).

## Building blocks (3.11.0, approved 2026-11-23)
- New UI builds from the building blocks of `ui-src/js/core.js`, not from its own copies:
  `confirmDialog` (confirmation; red button unless `kind` says otherwise; an error keeps
  title and icon), `gateButton` / `ackGate` (a condition or a tick enables the action
  button), `guarded` (error of an action), `input`, `checkbox`, `radio`, `field`,
  `checkLine` (ok, warn, err, run, wait), `deviceChoice` ("All" or a list of devices),
  `passwordCopy`, `filePassword`, `startDownload`, `cell`, `tn` (singular/plural),
  `fmtSize`, `modelGen`, `searchText` / `matches`, `table` (head row), `diffTable`
  (differences: setting, values, the last one highlighted), `selectList`, `externalLink`
  (new tab, `noopener noreferrer`), `card` / `cardHead` / `empty` / `emptyCard`, `isoDay`
  (YYYY-MM-DD), `labelTip` (tooltip and accessible name), `reloadAfter` (request, reload or
  error message), `reading` / `readFirst` (dialog "Reading … from the Shelly"),
  `bulkResults` (result rows of a step over multiple devices; a row text may be nodes, e.g. the SHA-256 of a certificate).

## Dialogs (mockups approved 2026-11-12)
- Divider lines under the title and over the buttons, titled sections, value lists
  with fixed label column (34 %, min 96 px), 4 px rows and thin lines, empty rows
  hidden, "Version a → b", model with "Gen n", small SHA-256; buttons unchanged.
- **Dialog title icon** (20 px, `modal(…, titleIcon)`): changelog, delete (red), upload
  (all steps incl. errors), installation dialog (red chip), downgrade (history icon),
  certificate dialogs: lock (grey: "Trust this certificate?", "Trust n certificates?") and
  "!" (red `ti-alert`: "Certificate changed", "Back to HTTP?"; 3.14.0); lock also for "Set up
  HTTPS certificate?" and "Replace HTTPS certificate?", the red trash for "Remove HTTPS
  certificate?" – each in all steps incl. progress, result and errors (3.15.5).
- **Dialog rules (2026-11-22):** (a) every delete dialog
  has the red trash icon before the title ("Delete firmware?", "Delete unknown file?",
  "Delete log entry?", "Delete all logs?", "Remove from list?"), every downgrade dialog the
  downgrade (history) icon, in all steps incl. errors. (b) Multi-step dialogs: step 1 is
  always "Continue" in blue; only the last button that triggers the action is red. (c) An
  error dialog keeps the title (and icon) of the dialog it comes from (e.g. "Install
  update?", "Delete firmware?", "Save settings?"); errors without a dialog keep their
  short title ("Check", "Ignore", "Settings").
- **Input errors (3.11.0, approved 2026-11-23):** an
  error about the entries of a form step stays in that step, below its content (red text,
  announced), and every entry stays as typed or chosen: a check before sending (no file,
  no password, passwords differ, no device) and a refusal of the sent entries (upload,
  store import, backup import (one backup or the backup store), schedule, upload values, NTP server, power-on action).
  An upload or import that was refused shows the step again with the chosen file and
  the password. Errors after a confirmation step keep the error dialog of rule (c).
- **Tables in dialogs (2026-11-22, F1, U7):** plain tables, left-aligned, on every width
  (not the Devices table or phone tile layout). Phones: "Install n updates?" shows two-line
  entries (name; below it IP · installed → target · source, mockup `M9`); desktop keeps
  the table; "Power-on action" stays a table.
- Status dialog (row menu entry "Device details"): title = device name, message left /
  status pill right, sections Device health (read live, see `devices.md`), Firmware, Device
  (Model with "Gen n", Firmware ID, NTP; empty rows hidden) and History. The phone list
  ("Details" in the tile) shows the same values, except Device health and HTTPS certificate
  (dialog only; the tile has no certificate rows, see `devices.md`).
- **Keyboard (3.11.0, approved 2026-11-23):** a redraw
  of a tab keeps the keyboard focus on the same control (rows and tiles are matched by
  their `data-key`, the control by its label). A dialog is named by its title and starts
  with the focus on its first control (the close icon) unless it focuses a field itself
  (approved 2026-11-23); a step that removes the
  focused control moves the focus there too; closing returns it to the control that
  opened the dialog. The X and Escape do what "Cancel" / "Close" of the step does
  (discard a staged upload or import, return to the list of the device's backups).
  A step that must not close without its own button (the keys of device backups) opens
  again when the browser closes it by itself (Escape pressed again and again, the back
  gesture of a phone). A closed dialog keeps none of its content in the page (one-time
  passwords, keys, typed passwords). Escape closes the row menu and returns the focus to its ⋮ button.
  Column heads sort with Enter and Space and carry `aria-sort`; the tabs carry
  `aria-selected` and name their panel. Error and warning messages in dialogs are
  announced (`role="alert"`), successes as status. No arrow keys in menus and tabs.
- **Row menu (⋮), five groups with separators:** 1 Check for updates, Install update,
  Offer update now (only while an update is on hold), Downgrade (only while "Allow downgrades" is on; hint below it
  while scheduled or while a stored version is offered without the update server's answer) | 2 Device details, Reload device info ("Not available" hint
  below it), Open web UI | 3 NTP server, Power-on action, Eco mode, Device password,
  HTTPS (3.15.5, always enabled: opens the HTTPS popup, see `docs/ui/devices.md`), Backups (3.11.0) |
  4 Ignore / Resume device (removed devices: Remove from list) | 5 Restart (red). Phones:
  every entry incl. "Open web UI" 44 px high.
- **Message dialogs (2026-11-19, variant B):** large round icon (40 px circle, 24 px
  icon) left of the text, text in the normal colour: success green check, error red X,
  warning yellow "!" (e.g. not applied / not read back). Neutral notes ("Nothing
  changed.", "This device has no …") without icon. Success: device settings saved,
  restart sent, password done.
- **Password dialog (2026-11-19, variant A):** checkbox "Store in this app" (checked)
  indented directly under the selected mode "Enable protection" / "Change password"
  (it sits inside the group of modes: the chosen mode is read from the radio buttons
  `pw-mode` only, the bulk dialog from `bulk-mode`, never from the tick).
  Storage note as box: checked → Gen2+ yellow (hash), Gen1 red (plain text), each plus
  the reminder for the HA Shelly integration; unchecked → red box "Not stored in this
  app: …" plus the reminder. Result of enable/change/remove: success icon plus a yellow
  box to update the password in the HA Shelly integration. The yellow "Keep the
  password safe …" warning stays. Value list under the strip: only "Stored in this app"
  (the protection state stands in the strip, 2026-11-22). Storing an existing password:
  button "Test & store". The dialog reads the protection live from the Shelly when it
  opens ("Reading current values from the Shelly …" like the other device dialogs; one
  request to `/shelly` without credentials); strip and modes follow that value, not the
  one of the last check (Q2, approved 2026-11-29). Without an answer a stored password
  can still be deleted: the dialog then offers only "forget", with the reason in a yellow
  box and the strip "Unknown". Gen1: 1–50 characters (the field takes no more; the server
  refuses a longer password too – for multiple devices as a whole while a Gen1 device is
  chosen, with the dialog's text; F6 a, approved 2026-11-29).
- **Password dialog, Gen1 user name (issue #26, spec of 2026-11-30):** Gen1 devices get
  the text field "Username" above the password field in the modes "Store existing
  password" and "Enable protection", prefilled with the stored name from
  `password/state` (`username`), else `admin`; the password label is then "Password". The
  field is hidden for change, remove and forget and for Gen2+, whose label stays
  "Password (user “admin”)"; for a Gen1 change the label names the stored user. The
  enable hint for Gen1 reads "Sets a user name and a password on the device.". The name
  is checked in the dialog like on the server (1–50 printable ASCII characters, no space
  or colon; the server's text).
- Phones (2026-11-19): `#dlg-body` top padding 12 px; warning toast as wide as its
  text, at most the width minus 16 px on each side.
- An answer that arrives after its dialog step was closed, cancelled or replaced opens nothing
  (`dialogStep`, `stepAnswer`; approved 2026-12-31).

## Page head (3.12.0, approved 2026-11-24)
- No status under the page title: running checks, installations, reloads, restores and
  schedule runs show in their rows, the progress line, the dialogs or their tab. The line
  under the title is only for errors (storage error, page could not load).
- **Progress line of a full check that waits for a running certificate run (approved 2026-12-27):** "Checking devices ·
  waiting until the HTTPS certificates are set up"; the check starts once the run has ended.

## Logs tab (3.12.0, approved 2026-11-24)
- Tick "Hide successful entries" (toolbar) hides every entry of severity success, not only
  checks; warnings and errors stay.
- The entry "compared after the update" opens like the other entries: the names of the first
  changed settings ("key: changed", no values; the device dialog shows them) and the scripts
  that stopped. After the new fields its line names "· n removed fields" when the firmware
  removed fields (count only, no names); removed fields alone keep the entry a success, so the
  tick hides it (2026-11-26).
- Kind "Default configuration" (3.15.0-rc1 findings A10): default configurations set, replaced,
  removed or failed and the stored passwords deleted, never a password; own filter "Default
  configurations" after "Backups" (no longer under Backups).
- Phone tile: when nothing is behind the summary (a cancelled scheduled check, a schedule run
  without devices), the reason or result stays the second summary line, with no chevron and
  no empty details.

## Toolbar and card heads (3.5.0, variant B)
- Same toolbar in all tabs: search, sort and filter only as small round icons (36 px
  desktop, 44 px phones); a click opens a popover under the icon (search field; sort:
  list of fields + Ascending/Descending; filter (3.8.0, replaces the chips): title
  "Filter", one entry per filter with its count right, the chosen one in the primary
  colour with ✓ after the count, optional tooltip); a choice keeps the popover open;
  click outside, a second click on the icon or Escape closes; Enter in the search field
  closes it; dot on the search icon while a search text is set and on the filter icon
  while a filter other than "All" is chosen. Logs: search and filter icons. Start:
  "All", popover closed. Devices (3.12.0): the area filter icon follows the filter icon
  while a device has an area (see `devices.md`).
- Desktop order: icons, tab extras right. Phones: icons in row 1, tab extras in row 2,
  popover full width under row 1; "Upload firmware" as round icon at the right end of
  row 2; the Devices row 2 (column chooser) is not shown.
- **Header checkbox (3.8.0, desktop):** the checkbox of the updates card head stands
  exactly above the row checkboxes (same left edge); the title keeps its place.
- Card heads (device groups, firmware IDs, settings cards) in Title Case, 16 px and the
  same weight (500, design E4).
- App title (H1, 2026-11-21): "Firmware Manager for Shelly"; the sidebar entry
  (`panel_title`) stays "Shelly Firmware".
- **Beta mark (3.8.0):** a pre-release (version with a suffix, e.g. `-rc1`) shows a small
  red superscript "(beta)" right of the app title (desktop and phones); inside HA on
  phones (title hidden) it stands on its own line above the header pills, left. A
  final version never shows it (set by the server, `web_ui.is_beta`, test in
  `test_web.py`).
- Phones, title bar (H1): inside HA the app title is hidden; the pills "Last checked …"
  and "Every n days · HH:MM" stacked on the left (ellipsis if too long), "Check now"
  right, vertically centred, never wraps.
- **Cycle pill tooltip:** "Next automatic check: <time> (<zone>)", or "Automatic check due
  since <time> (<zone>)" while a check is due (start delay, first-start question open; the
  server names the due time, so the state does not change from poll to poll; F12 a,
  approved 2026-11-29).
- **"Check now" (F9 a, approved 2026-11-29):** greyed out with the reason as tooltip while
  the server names one (`scan_blocker`: first-start question, a check, installations, a
  schedule run, a store or backup import, a reload, a restore); the API refuses by the same rule.
- **Line under the header pills (live test rc2, approved 2026-11-23):** only for
  installations, a device info reload, a restore and storage errors; never for a check
  (a single check shows "Checking …" in its row, a full check its progress line) or a
  schedule run.
- **"Check now" in the Settings tab (2026-11-22):** hidden there (it belongs to the
  device data), its place is kept so the header does not move when the tab changes; all
  other tabs show it.

## Texts, controls and design basics (2026-11-22)
- **Spelling (T1–T3, T6):** card titles and status labels in Title Case; menus, buttons,
  filters and tags in sentence case with a capital start ("Device details", "Latest",
  "Intermediate"). "Gen 2" for one device; "Gen1"/"Gen2+" only as a group in running text.
  One ellipsis form with a space ("Checking …", "Loading changelog …"); a shortened value
  keeps "…" without space (SHA). Buttons carry no "…" (a dialog may follow). "Save" for
  settings, "Store" for keeping something in this app ("Test & store").
- **Icons in buttons (T8):** before the text ("Upload firmware", "Export firmware", "Import
  firmware", "Export backups", "Import backups", "Device passwords").
- **Controls:** fields and selects with the strong line colour on every width (at least
  3:1, mockup `M6`); buttons are tonal and cards and phone tiles have no line (design E4
  below). Heights (U10): desktop
  33 px for text buttons (also "Check now" and dialog buttons), fields, selects and the
  time field (mockup `M8`; icons, pills, "Install" and tabs unchanged); phones 44 px for
  all of them and the file chooser, except the compact device tile (design E4: pills and
  "Install" 26 px, "Details" 28 px; approved). Checkboxes and
  radios are the app's own (18 px, rounded, primary colour, label in the text colour);
  the file chooser's button like a normal button.
- **One disclosure sign (U3):** a chevron after the text (down when closed, up when open):
  "Details" of the phone tiles, "For n devices", log entries (desktop and phone tiles),
  changelogs and groups in dialogs.
- **IP addresses (U11):** normal font with equal-width digits everywhere (table, tiles,
  dialogs); the link of the table stays blue and underlined.
- **Design 3.12.0 (mockups `3.12.0-ui` sheet 07, 11 a, approved 2026-11-24):** T7 times
  without a value read "never" everywhere ("Last update", "Last backup"), every other empty
  value "–" (e.g. "Exported" of a store file); T9 warning boxes of dialogs with radius 8 and
  the tint of the notice bar (the red box stays red); T10 red trash icon before "Delete all
  logs"; T11 log time and host name in the normal font with equal-width digits – monospace
  only for SHA-256, file names and passwords.
- **Design tokens (`ui-src/style.css` `:root`):** font sizes (11 tags and section
  titles, 12 secondary and hint text, 14 text, 15 tile names, 16 card heads; app and
  dialog titles apart), radii (8 pills, 12 fields/menus/popovers/notices/tooltips/list
  rows, 14 tags/dialogs/status strips, 16 phone tiles, 24 cards, round buttons and tabs),
  two lines (fine = theme divider, strong = at least 3:1), two tinted surfaces
  (`--surf`, `--surf-hi`), one warning text colour (`--warn-text`), control height
  (33 / 44 px). New styles use these tokens.
- **Design E4 (3.13.0, mockups `design-modern`, approved 2026-11-24):** surfaces tinted
  instead of lines – with the base colour of the Settings tab (3.13.0, approved 2026-11-26):
  "Default" tints them from the text colour (neutral grey) while the accents (lines, fills,
  icons, link text, focus outline, ticks) keep the theme's primary colour; a chosen colour
  replaces the primary colour for surfaces and accents together. Page in the card background, cards
  `--surf` (light themes 4 %, dark 7 %), buttons, tool icons and the tab strip `--surf-hi`
  (10 % / 16 %; the scheme is read from the HA theme). Buttons tonal (tint, link text
  colour, no line), "primary" filled. Tabs: one rounded tinted strip, the active tab
  raised in the card background (phones: full width). App icon (52 px) left of the
  title and the header pills on wide screens. Rows of the tab lists (Devices, Firmware,
  Schedules, Backups, Logs, Other Shellys, unknown files) are bands in the card
  background on the tinted card, 3 px apart; tables and lists inside dialogs keep the
  fine lines (V12). Phone tiles without line, compact (Devices: "Review & install"
  right-aligned on its own line above the card title); Logs and Backups tiles tinted.
  Selects with an own chevron, the date field like every field (V3); status strips of
  the device dialogs tinted (V4); long device lists of dialogs (device passwords,
  downgrade versions) scroll in a box (V5); installation dialog on wide screens 820 px
  with "Device" and "Firmware" side by side (V6).
- **Warning text (3.11.0, live tests rc3 and rc4, 2026-11-23):** every yellow text uses
  `--warn-text`: log lines, tags, pills, "Unsaved changes", the header status and hints.
  It is the warning colour turned towards orange (70 % warning, 30 % error colour), then
  mixed 50 % towards the text colour: at least 5:1 on cards and unread log rows in the
  light fallback colours, at least 8:1 in the dark ones, and clearly apart from the green
  success text. The pure warning colour stays for lines, fills and icons.
- **Contrast of coloured text (3.11.0, mockups `3.11.0-kontrast` variant A, approved
  2026-11-23):** coloured text (links, new version, active tab, chosen entry, error text,
  grey tags) is mixed towards the text colour (`--link-text`, `--error-text`,
  `--tag-text`) and reaches at least 4.5:1 on cards and unread log rows in the light and
  dark fallback colours; the theme colour is used pure only for lines, fills and icons.
  Icons that are links or mark a chosen entry (link icons, tick of the chosen filter,
  "Kept" pin, opened toolbar icon) use the link text colour.
- **CSS building blocks (3.11.0, approved 2026-11-23):**
  `ui-src/style.css` is one file in the order tokens, base, building blocks, page head and
  tabs, then one section per tab with its own phone block. A coloured state reads `--tone`
  (pills, action icons, status strips, message and check-list icons), set by a state class
  mapped to a tone (`p-`, `s-`/`c-`, `t-`, `msg-`, `prechk`); there is no separate tone
  class (2026-11-26). Neutral is the default. Rows of a list in a dialog share one line
  rule (fine line, none under the last row), rows of a tab list one band rule; phone tiles
  have the card background, no line and the tile radius (one rule for Devices and
  Schedules; Logs and Backups set it in their tab, after their own rules for the last
  row). The Devices table is `:where(.dev-table)`, so its rules never reach a table in a
  dialog. A button with an icon before its text is `.icon-text` (`.sm`: 16 px icon).
  Tokens also cover the monospace font, shadows, layers, icon sizes, the beta colour and
  the success text; `[hidden]` always hides. New UI uses these blocks and adds CSS only
  for its own grid or layout.
- **Motion (3.14.0, 2026-11-30):** the only moving parts are the spinner, the disclosure
  chevron and the pulsing ring of the certificate pill (`cert-pulse`: box-shadow in
  `var(--tone)`, 5 px, 1.6 s, infinite; phase from the clock by a negative
  `animation-delay`). Every one of them stops under `prefers-reduced-motion: reduce`. A ring
  or shadow that grows outside an element must fit into the padding around it (the Devices
  table scrolls sideways in `.dev-scroll`, cards clip with `overflow: hidden`). The colour
  change of "Shelly server …" is no motion (an animation of `--tone` without duration).

## Tooltips
- **One tooltip (2026-11-22, U4):** every tooltip is the app's own dark tooltip, none
  uses the browser's `title` (icon buttons, toolbar tools, "Install", IP link, column
  heads, "Check now"): `setTip` (text in `data-tip`) or `attachTip`.
- **Touch devices:** a touch tap shows the tooltip of elements without an own
  action (`attachTip(node, text, true)`: device names, Gen1 version, schedule pill,
  SHA-256, "Uploaded", "Intermediate") and the tooltip of a disabled button (pointer events, no click); a
  tap that opens a popup or triggers another action is unchanged; the Firmware-tab info
  icon stays as it is. Touch is detected by the last `pointerdown` type; a second tap
  hides only a tooltip shown by a tap.
- Device names: "Home Assistant device name: …" / "Shelly device name: …".

## Tabs, start of an installation, language (3.10.0, mockups `3.10.0`, approved 2026-11-22)
- **Tabs (F8, F9, F11; 3.11.0 F1; 3.16.0 approved 2026-12-19):** Devices, Firmware, Schedules, Backups & Config,
  Logs, Settings; "Schedules" with the calendar-clock icon, "Backups & Config" with the backup-restore icon.
  Phones: only the active tab shows its name, the others only their icon (variant B); the active tab keeps its
  full name on every width. Where the strip does not fit (360 px) it swipes sideways (no visible scroll bar, no
  sheet); the active tab is scrolled into view on a tab change and on resize.
  The device action icon for the Shelly's own schedules is named "Device schedules".
- **Page behind a dialog (3.11.0, approved 2026-11-22):** while a dialog is open the page
  behind it does not scroll (the dialog scrolls inside); a click outside does not close
  a dialog.
- **Installation dialog, section "Start" (F1, F2, F6):** radios "Now" / "Install
  at" with date and time (once, at most 7 days ahead, time zone of Home Assistant); with
  "Install at" the red button reads "Approve & schedule", the title stays "Install
  update?", the hint under the fields names the conditions (F3) and where to cancel. A
  beta needs its tick also when scheduling. The section stands above the changelog
  (live test rc1, approved 2026-11-22). The time must lie after now and at most 7 days
  ahead (time zone of Home Assistant); outside it a red line under the fields names the
  limit (the server's texts) and the button stays disabled; a refusal of the server is
  translated (3.13.3, F3 a, approved 2026-11-29). For a device removed from Home
  Assistant "Install at" is greyed out with the reason below the fields (`plan_blocker`;
  F2 a, approved 2026-11-29).
- **Logs tab, unread entries (live test rc1, approved 2026-11-22; 3.11.0, red: F10 b,
  approved 2026-11-23; 3.13.1, variant B, approved 2026-11-26):** a small red dot (8 px,
  ring in the colour of the tab strip) on the top right of the tab icon, desktop and phones; it
  lies over the icon, so the tab width never changes (no jump), while the log holds an error entry
  newer than the newest entry this browser has shown in the Logs tab – warnings and
  successes never set it; opening the tab clears it. The entries that were unread at that
  moment carry a bar in the primary colour on the left until the tab is left; entries of
  one device are not grouped (design E4, approved 2026-11-24).
- **Language (F20–F25):** card "Display" at the end of the Settings tab with "Language"
  (below it "Base colour", an app option saved with "Save settings", see `settings.md`):
  "Same as Home Assistant" (default, fallback English), English, Deutsch, and since 3.12.0
  Nederlands, Français, Italiano, Español, Polski, Português (own names); applies at once,
  per browser, not part of "Save settings"; the page reloads on the Settings tab, with unsaved
  settings the dialog "Unsaved changes" asks first (`settings.md`). German uses "du" (without address where
  possible). Logs tab: controls, filter and weekday translated, the entries stay English
  including their type and outcome labels. Dates and times keep the form
  "2026-11-23 03:00" in every language. Texts from the server or the Shelly stay English.
  No in-app note on machine translation (README only). German terms:
  Geräte, Zeitpläne, Einstellungen, Jetzt prüfen, Updates verfügbar, Beta-Updates, Achtung,
  Aktuell, Bereit, Verfügbar, Geplant, Fehler, Installieren, Prüfen & installieren,
  Freigeben & einplanen, Rückweg, Firmware-Ablage, Prüfungen, Gerätepasswörter, Erweitert,
  Anzeige; unchanged: Firmware, Logs, Changelog, Downgrade, Beta, Cloud, Gen 2. The Status
  column of the Devices table is wider in German, so "Installieren" stays beside its
  pill (final build 3.10.0).

## Approved details moved from DECISIONS
- Status pill of an untrusted or changed certificate: variant C, pulsing (see `devices.md`, `cert-pulse`).
- A "(beta)" label in red superscript only on pre-releases (see "App title" above); the user interface offers 8
  languages (English plus seven machine translated, see "Language").
