# Code map – stored data

Part of `docs/CODEMAP.md`; read when you change stored fields or files below `/data`.

**Stored data (`/data`, private to the app)**

| File | Content |
|---|---|
| `settings.json` | all app options of the Settings tab (`app_options.KEYS`, complete set with defaults – e.g. `base_color`: `default\|blue\|teal\|green\|violet\|orange`, default `default`; `write_settings`, fsync); missing at the first start of 3.11.1 or a fresh installation: `main.load_settings` takes over the options the Supervisor kept (`/addons/self/info`) and empties them. Every value is checked at the start like at the take-over (`app_options.read_settings`): an invalid one gets its default and is named in `Manager.settings_warning` (status strip). `settings.damaged` = an unreadable file set aside at start (also a warning for that run). `options.json` (Supervisor) holds only the hint field `settings` |
| `state.json` | `{devices, last_scan, firmware, schedule, schedules, first_start_open, first_start_notified, gen1_imports_marked, unknown_files, others, listing, getting_started, connection_test}` (`gen1_imports_marked` missing = state of 3.8.0 or older: all Gen1 entries become `import` once at the start, `mark_gen1_imported`) (`ui`/`ui_version` of versions before 3.3.0, `keep_unknown_files` and `download_base_confirmed` (before 3.13.2) are ignored and dropped at the next save); written with fsync. `state.bak` = the save before the last one (loaded when `state.json` is missing or unreadable), `state.damaged` = an unreadable state file set aside at start. `unknown_files`: names of firmware files the store does not list (never deleted automatically; reported in the log once); `others`: read-only list of other Shellys `{id, name, kind, model, firmware, gateway}` (`manager_checks.other_shellys`); `listing`: Shellys of the Shelly integration Home Assistant knows but the app does not list `{listed, missing: [{name, model, reason: disabled\|discovered\|ignored}]}` (`_update_listing`, full checks only); `getting_started`: card "Getting started" shown (true only for a fresh installation until **Hide**); `connection_test`: last connection test `{ok, device, ip, seconds, error, at, url}` (the UI sees it only while `url` equals the current download base URL) |
| `firmware/` | `<sha256>.<zip\|bin\|gbl>`; temporary `.part-*` (downloads, staged uploads, staged store imports and exports; removed at start) |
| `events.json` | activity log, one JSON object per line with `id` (3.0.0: one JSON array, converted once; IDs added once by 3.1.1); install entries may carry `restarted` (Restart & install) and `two_step` (confirmed in two passes) |
| `credentials.json` | `{device id: {"gen": 1, "password", "user"?} \| {"gen": 2, "realm", "ha1"}}`; `user`: the Gen1 user name, written only when it is not `admin` (an entry without it signs in as `admin`; Gen2+ always `admin`); `realm`: the Gen2+ realm the password was tested against, normally the Shelly device ID, the former 2.2.0 ID (`auth_domain`) after "store" on a 1PM Mini Gen3/Gen4 still bound to it |
| `backups/` | backups of device settings (`backup_store`): `<id>.sfmb` (16 hex; encrypted with the key of the app), `index.json` (`{backups: [{id, mac, gen, at, reason, note, device, model, type, fw, parts, digest, size, kept, imported}]}` – what the lists show, no settings; also the hidden rows of files that cannot be opened or read, so their marks survive; rebuilt from the files if lost), `key` (32 random bytes, 0600; never part of a download or an export; never overwritten: one of the wrong size is renamed to `key.damaged-<time>`) |
| `changelog.json` | last fetched page per generation: `{"1"\|"2": {"fetched", "versions": {version: {"date", "entries"}}}}` |

Device entry (`state.devices[<HA device id>]`): identity `name`, `shelly_name`,
`gen`, `type` (firmware ID / app), `model`, `mac`, `shelly_id` (Gen2+ device ID, the `Shelly.SetAuth` realm; also taken from the live `/shelly` answer of a password action if it has the same MAC suffix as the known ID or MAC; an empty one never replaces it),
`origin` (`http://<private ip>:<port>`, or `https://<private ip>:443` once the device redirected plain HTTP to HTTPS – kept while Home Assistant reports http at the same IP), `tls` (certificate pin of an https device: `{sha256: 64 hex lower, since: YYYY-MM-DD, at: seconds}` – `at` ranks pins of one origin trusted on the same day, missing in pins stored without it; set by trusting the certificate, moves with a merged second registry entry, gone with Remove from list; fills the pin registry `device_tls` keyed by origin), `tls_seen` (certificate presented at the last failed attempt or read by the review dialog: `{sha256, issuer, not_before, not_after, at}`; dropped once a request with the pin succeeds and on trust; a damaged `tls`/`tls_seen` is dropped at the start; both state.json only – never exported, the UI gets `cert` of `public_state`, the bug-ticket text the state only), `version`, `build`; check `status`
(`up-to-date|available|ready|installing|unconfirmed|error|asleep|unregistered|skipped`; `unregistered` only from older versions, shown as not checked),
`message`, `error_level`, `last_check`, `last_success`, `last_update`,
`info_refreshed`, `offer_version`, `notified_version`; provided update `file`,
`sha256`, `size`, `pending_version`, `pending_build`, `source_url`, `offer_source`
(`manufacturer|store|upload`); settings `ntp`,
`eco`, `ap`, `ap_config` (Gen2+ access point: `{ssid, open, range_extender}`, None where not reported; never a password; Gen1 None), `ble`, `ble_proxy` (Home Assistant's Bluetooth proxy script runs), `cloud`, `cloud_connected`, `debug_ws` (websocket debug log, Gen1 unsupported), `outputs`, `actions`, `schedules`, `auth_enabled`,
`battery` (sleeping battery device, read from the device while awake: Gen2+ `wakeup_period` > 0 in the sys status (checks, reloads and the read after a restore: `Sys.GetStatus`, or with the cloud on `Shelly.GetStatus` together with `cloud_connected`) or the sys config, Gen1
`sleep_mode.period` > 0; kept while the device does not answer; without a value of the device a Shelly battery sensor in HA sets it), `battery_source` (`device|home_assistant`), `settings_error`, `settings_at` (time the settings were last read from the device: check, reload, dialog read); `area` (name of the Home Assistant area, None: none; kept when the area registry cannot be read); `unreachable` (last check: no answer, not asleep; shows "Not reachable" and Try again); `after_update` (comparison after an update with a "Before update" backup: `{at, backup_at, from_version, to_version, changed, new, gone, changed_count, new_count, gone_count, scripts: {before, again, stopped}, seen}` or `{at, error}`; `gone`: `[{key, before}]` fields of the backup the device no longer reports inside a component it still reports (removed by the firmware, no change; not the device field `removed`), at most 100 per list like `changed` and `new`; `seen`: "Seen" clicked, no line below the firmware; dropped by the next installation and by a check of the device, except the check after an intermediate version); `host_name` (host name of `configuration_url`, else `<shelly_id or gen1_hostname>.local` (a Shelly name does not change it); looked up at every check while option `resolve_host_names` is on, None unless it resolves; dropped at the start while it is off; display only), `gen1_hostname` (Gen1 `/settings` `device.hostname`), `address_issue` (`{reason: missing|unresolved|not_private, message}` while the registry gives no usable address); removed `removed` (time it left the registry; Ignored mark dropped), `removed_reachable` (answered at its last address at the last check); flags `ignored`; runtime only (not trusted after a restart)
`ota_progress`, `ota_phase` ("restarting"), `downgrade` and `downgrade_from` (section before the downgrade; both dropped at start); `updated` (confirmed or unconfirmed installation, until the next full
check or single check of the device), `install_failed` (failed installation, not a downgrade: file stays
provided for a retry, same lifetime as `updated`), `store_fallback` (Gen2+: server not reachable,
newer stored version offered for a manual installation; ends at the start of the next check of the device – set again
only if that check cannot ask the server; a check that fails before (no usable address, no answer, an error of the
device) discards the offer and its file, the device shows the error; also discarded by a downgrade, which it blocks:
`downgrade_blocker` `store_fallback`),
`step_target` (Gen2+: provided version is an intermediate version; newest version or ""), `beta` (provided version is a beta of the update server), `planned` ("Install at": `{at, by, on, sha256, version, target, beta, restart, fallback_ack}`, see `manager_schedules`), `offer_date` (build date of the provided version, ISO date), `hold` (`{version, built, until}` while option `offer_after_days` holds a new version back; the device stays up to date), `hold_released` (version "Offer update now" released for this device), `backup_failed` (`{at, reason: password|asleep|unreachable|failed, message}` after a failed backup, until the next successful one). Memory only: `Manager.activity` (`waiting|checking|server|downloading|reloading`), `Manager.restarting` (restart
from the app: device ID -> event, set when it ended), `progress`,
`installing`, `install_steps` (running step of an installation; `second_pass`: second pass of a two-step update; `signin_refused`: a sign-in refused after the update command, no further signed request), `reloading`, `device_checks`, `downloads`, `_provisions` / `_provision_waiters` / `_fetching`, `_upload` / `_import` / `_export` / `_backup_download` / `_backup_import` (`Pending`), `_scan_user` / `_check_users` / `_verifying` /
`_fresh` (running checks only), `_ha_cache` / `_ha_drop` / `_ha_reading` (answers of Home Assistant reused by single checks for `HA_CACHE_S`, see `ManagerCore._ha_cached`).

Firmware entry (`state.firmware[<file name>]`): `type`, `gen`, `version`, `sha256`,
`size`, `downloaded`, `https` (downloads), `source` (`download|upload|import`; `import`: every
file of a store import, unverified – Gen2+ becomes `download` with `https` once an offer URL names its
SHA-256),
`sha_checked` (uploads), `changelog` (`{"date", "entries"}` of this version, set once
the changelog page lists it; never requested again), `intermediate` (true once a check
provided the file as an intermediate version; never set for older files), `adopted` (read back from the
disk at the start; Gen2+: removed once an offer URL names its SHA-256 – until then not provided, no store
fallback or downgrade).

Schedule entry (`state.schedules[]`, see `timetable.py`): `id` (12 hex), `name`, `on`, `action`
(`restart|cloud_on|cloud_off|ble_on|ble_off|backup`), `pause` (restart only), `time` (HH:MM),
`repeat` (`{kind: daily}`, `{kind: weekdays, days}`, `{kind: every, n}`), `devices` (`"all"`,
device IDs or `{areas: [names]}` ("" = without area; resolved at each run, `timetable.chosen_devices`); empty only on a switched-off schedule whose devices were removed from the list), `anchor` (first day of "every n days"), `next` (epoch, None while off), `last`
(`{at, severity, text}` with `counts` of a run – `done`, `total` (chosen devices incl. left out), `run` (acted on), `unreachable`, `refused`, `left`, `unchanged` (backup: settings as in the newest backup), `asleep` (backup: battery devices that did not answer) – or `reason` of a missed run).

Backup (`backups/<id>.sfmb`, payload `{meta, data}`): `data` Gen2+ `{config, scripts: [{id, name, enable, running, code}],
schedules, webhooks}`, Gen1 `{settings, actions}` (`actions` None: not readable, `parts.partial`), plus
`protected` (password protection at the time of the backup; compared, never written). Never in it:
passwords and keys, the key-value store, the Bluetooth proxy script of Home Assistant. A backup belongs
to a device by its MAC address. A store export carries the backups as `Backups/<MAC>/<id>.sfmb`,
encrypted with the key of the export password (manifest list `backups`).
