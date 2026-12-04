# UI decisions: Schedules tab

Part of `docs/UI_DECISIONS.md` (approved, binding; change only with approval, in the same commit
as the UI change). Read when you change the Schedules tab or the schedule dialog.

## Schedules tab and dialog (3.10.0, mockups `3.10.0`, approved 2026-11-22)
- **Tab (F10):** toolbar note "Times in the time zone of Home Assistant" and "Add
  schedule" (plus icon). Card "Schedules · n": on/off checkbox, name (free text; restart:
  pause below it), action with icon, repeat, devices, next run, last run (time, outcome
  tag Success / Warning / Error / Missed, short result), pencil and red trash; switched-off rows
  dimmed. Card "Scheduled Installations · n": device, version (with "Beta" tag), install
  at, approved (time · user), "Cancel". Phones: tiles with labelled lines and the strong
  line (see `common.md`). Empty state
  names both ways (add a schedule; "Install at" in the installation dialog).
- **Dialog "Add schedule" / "Edit schedule" (F12–F15):** name, action (Restart, Cloud on,
  Cloud off, Bluetooth on, Bluetooth off – one action per schedule), pause between devices
  in seconds (restart only, default 3, 0 = all at once), time, repeat (Daily / On weekdays
  with Mon–Sun / Every n days), devices (All Shellys, new ones included automatically /
  selected list with tags "Ignored", "Battery", "Removed", "No Bluetooth", "Bluetooth
  automatic" (firmware 2.0+, 2026-11-28), "No cloud"),
  "Schedule is on"; hint which devices a run leaves out; yellow box for a Bluetooth proxy
  of Home Assistant, saving stays possible. Buttons "Cancel" / "Save" (blue). An error
  (e.g. no name) appears in red below the fields; the dialog stays open with all entries
  (live test rc1, approved 2026-11-22).
- **Run now (F19 b):** play icon before the pencil of each schedule; confirmation dialog
  "Run schedule now?" (blue "Run now"); greyed out with "Not available – <reason>" as
  tooltip while another run, a check, installations, single-device checks, a reload, a
  restore, a backup run, a store or backup import or the first-start question block a run
  (`run_blocker`); the API refuses by the same rule (F9 a, approved 2026-11-29).
- **Running and last result (live test rc1, approved 2026-11-22):** a run shows "Running …" under
  "Last run" only; no line under the page title. Counts relate to all chosen devices,
  left-out ones included ("2 of 3 restarted · 1 left out").
- **Device removed from the list (review 3.10.0, F3 a, approved 2026-11-22):** it is struck
  from every schedule that names it (log "changed"); a schedule left without devices is
  switched off and shows "No device" until devices are chosen again. A device back in Home
  Assistant with a new ID stays in its schedules.
- **Logs (F18):** kind "Schedule" and filter "Schedules": one entry per run (name, action,
  devices, duration, result; findings expandable), "missed" as warning, creating, changing
  and deleting a schedule; scheduled installations under "Installation".
- **Action "Backup" (3.11.0, F9, approved 2026-11-22):** sixth action with the backup
  icon, no pause. A run stores a backup only for devices whose settings changed since
  their newest backup: "n stored · n unchanged · n not backed up" (plus "n left out").
  Battery devices are tried; one that is asleep is counted on its own ("n asleep", as in
  "Back up now") and does not change the outcome, so "left out" matches "n left out at
  the moment" under Devices (live test rc3, 2026-11-23). Log lines of a run are coloured
  like "Back up now": stored and unchanged ("unchanged – same as the last backup") green,
  asleep yellow, not backed up yellow or red; left-out devices in the normal text colour.
  The result under "Last run" wraps only between its parts. A device that should
  answer and does not (or whose last check failed with an error) makes the run an Error
  (live test rc2, approved 2026-11-23). Logs: kind "Backup" and
  filter "Backups" (stored, failed, restored, deleted, downloaded, imported, removed by
  the limit; default configurations have their own kind and filter, see `common.md`); the run of a schedule stays one entry of the kind "Schedule" and is shown
  by both filters.
- **Areas (3.12.0, C1 8 a/c, approved 2026-11-24):** third choice "Areas (new devices of an
  area are included automatically)" between "All Shellys" and "Selected devices", offered
  while a device has an area: the areas and "Without area" to tick, each with "n devices";
  the radio shows the device count. Stored as areas, resolved at every run. The list names
  "Areas: A, B (n)".
- **Backup type (3.15.0, PLAN.md decision 8):** field "Backup type" for the action Backup:
  App backup / Device backup (native). The device backup is offered only while "Store keys
  of device backups" is on; otherwise greyed out with the explanation and the setting. A
  run of device backups backs up every device (restart, no "unchanged"); devices that cannot
  get an app backup ("n stored (x device backups, y app backups)", warning). Switching the
  setting off pauses these schedules (off, hint "No device backup without stored keys"
  under the name) until they are saved again; "Run now" is refused meanwhile.
