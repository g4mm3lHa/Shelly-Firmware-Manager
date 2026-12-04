# Code map – HTTP API

Part of `docs/CODEMAP.md`; read when you change routes: the table and the middleware are in
`web_ui.py`, the handlers in the area modules `web_devices.py`, `web_firmware.py`, `web_backups.py`,
`web_schedules.py`, `web_settings.py` (shared checks and error translation: `web_base.py`).

**HTTP API (`web_ui.py`, Ingress only; writes need `X-CSRF-Token` + JSON ≤ 32 KB; binary bodies only on `BINARY_ROUTES` (upload, store import, backup import); every answer – also refusals of the middleware and the 500 for an unexpected error – carries `SECURITY_HEADERS`)**

| Route | Handler → Manager |
|---|---|
| `GET /` | page (CSRF token, asset version, saved base colour as `data-base-color` of the root element) |
| `GET /api/state` | `public_state` (ETag / 304 by `state_tag`: the running seconds of an installation step do not count, a new sign of life does; `start_id` is new with every app start; app-wide `scan_blocker`, `run_blocker`, `backup_blocker`, per device `plan_blocker`, `probe_blocker`, `cert` (null for http, else `{state: trusted\|untrusted\|changed, sha256 (pin, AB:CD notation), since, seen: {sha256, issuer, not_before, not_after}}`), `web_url` (`https://<ip>/` for an https device), `default_config` (`{supported, exists, created, error, max_size, read, password_stored}`, never the password) and `default_config_blocker`; app-wide `default_config_manage`, `default_config_passwords_store` (on only while both options are on) and `default_config_job` (`{id, device, replace, step, finished, ok, error, too_big, back_s, created, stored, store_error}` while a default configuration is set and until its result is closed); `schedule.next`: the next automatic check, while one is due its due time – no change from poll to poll; `backup_job` (`{total, done, finished, results, kind, steps, fallbacks, keys, keys_stored, device}` while a run of "Back up now" exists, never a key): `steps` device ID → running step of its device backup (`create` / `restart` / `wait` / `download` / `store`), `fallbacks` device ID → `gen1` / `battery` / `unsupported` for a device of a run of device backups that gets an app backup instead – set before its app backup starts, such a device never has `steps`) |
| `POST /api/scan` | `reserve_check` (by `scan_blocker`) + `scan` (background) |
| `POST /api/devices/{id}/check` | `reserve_check("device")` + `check_device` (409 also while the device restarts from the app) |
| `POST /api/devices/{id}/install` | `approval_matches` / `downgrade_*` + `install` (`confirm`, `sha256`, `restart`: restart the device first; downgrade: `downgrade` + `acknowledged`; a beta needs `beta_acknowledged`; `at` "YYYY-MM-DDTHH:MM" → `plan_install` instead, answer `{scheduled, at}` (400 outside the window of `timetable.install_time`, 409 by `plan_blocker`: device removed from Home Assistant); without `at` a scheduled installation is dropped – `cancel_plan("installed_now")`; an update: 409 by `install_blocker` (the rule the device list shows; a scheduled installation may be installed now), a downgrade by `downgrade_blocker`, also while a store fallback is offered) |
| `POST /api/devices/{id}/planned/cancel` | `cancel_plan` (`confirm`) |
| `POST /api/devices/{id}/offer-now` | `held_version`, `reserve_check`, then `release_hold` + check of the device (409 if nothing is held or the check cannot start; the hold stays then) |
| `GET /api/devices/{id}/signal` | `wifi_signal` (`{rssi}`, read now; None: cable; not readable → 409, shown as "unknown") |
| `GET /api/devices/{id}/downgrades` | `downgrade_versions`, `downgrade_blocker` |
| `GET /api/devices/{id}/changelog` | `changelog_for` |
| `POST /api/devices/{id}/settings/refresh` | `refresh_settings` |
| `POST /api/devices/{id}/settings` | `change_settings` (answer: `verified`, `not_applied`; `ap_config` = access point form `{enable, ssid, security: keep|password|open, password, accept_open, range_extender}` – the password (8–63 characters) goes to the device only) |
| `POST /api/devices/{id}/restart` | `restart_watched` (command; error → answer) + background `watch_restart` (`restarting` from the command until the device answers – a full check waits for it, a single check is refused –, else the device error) |
| `POST /api/devices/{id}/password/state` | `read_protection` (live `/shelly` before the password dialog: `{protected, password_set}`, Gen1 also `username` (stored name, else `admin`); refused by `edit_blocker` and for another Shelly at the address) |
| `POST /api/devices/{id}/password` | `set_device_password` (`mode`, `confirm`, `acknowledged`, `keep`, `username` (Gen1 store/enable, optional; change keeps the stored name; invalid or non-`admin` for Gen2+ → 400); Gen1 password > 50 characters → 400 before the device is contacted) |
| `POST /api/devices/passwords` | `set_passwords` (`mode` store/set, `devices`, `password`, `confirm`, `acknowledged`, `keep`, `username` (optional, Gen1 devices that are enabled or stored only); result per device, never the password; > 50 characters with a Gen1 device in `devices` → 400) |
| `POST /api/devices/{id}/ignore` | `set_ignored` |
| `POST /api/devices/{id}/reload` | `reload_device` |
| `POST /api/devices/{id}/probe` | `probe_device` (Try again: `{address, port, device}` steps – address in Home Assistant, device port open, device answers; no check, nothing changed; refused by `device_busy`) |
| `GET /api/devices/{id}/report` | `device_report` (`{text}`: Details for a bug ticket, masked; nothing sent anywhere) |
| `POST /api/getting-started/hide` | `hide_getting_started` |
| `POST /api/devices/{id}/certificate/probe` | `probe_certificate` (`{}`; reads the certificate the HTTPS device presents now, read only, kept as `tls_seen`; answers `cert` as in `public_state` with the fresh `seen`; a changed certificate that is the pinned one again: `reserve_check("device")` + `check_device` in the background when nothing blocks it; 400 for an http device; 409 while `menu_blocker` or a password action of the device) |
| `POST /api/devices/{id}/certificate/trust` | `trust_certificate` (`confirm`, `sha256` 64 hex, `acknowledged` (bool, required true for a changed certificate, also when the certificate read now differs from the pin); reads the certificate again and pins it only if it equals `sha256`, else 409 "The certificate changed while you reviewed it …"; 409 "The Shelly was checked meanwhile …" when a check moved it meanwhile; also 409 during a backup or schedule run; logged (kind `device`, action `certificate_trusted`, fingerprint shortened); then `reserve_check("device")` + `check_device` in the background when nothing blocks it; answers `cert`) |
| `POST /api/devices/{id}/certificate/http` | `back_to_http` ("Back to HTTP" for cert state `https_off`: `confirm` and `acknowledged` both required (400); 400 "HTTPS is not switched off …" in any other state; takes the evidence again – a certificate read on port 443 succeeds: 409 "The Shelly answers over HTTPS again …", a timeout there or no `GET /shelly` over plain HTTP with the same MAC: 409 "The Shelly did not answer over HTTP as the same device …"; refused like the trust (`_certificate_blocker(trust=True)`), also after the evidence; 409 "The Shelly was checked meanwhile …" when a check changed the origin or the state meanwhile; then origin `http://<ip>:80`, `tls`/`tls_seen`/`https_off`/`new_ip` dropped, pins rebuilt, logged (kind `device`, action `back_to_http`); then `reserve_check("device")` + `check_device` in the background when nothing blocks it; answers `{http: true}`) |
| `POST /api/devices/certificates/trust` | `trust_certificates` ("Trust all": `confirm`, `acknowledged`, `devices` = 1–200 `{id, sha256}`; untrusted devices only, each like the single trust (up to 4 at a time, a check each); changed, https_off, http, unknown and busy devices skipped with the reason; `{results: [{id, name, result: ok\|error\|skipped, message}]}`) |
| `POST /api/devices/{id}/forget` | `forget_device` (Remove from list; `confirm`; removed devices only; 409 also while its certificate is being trusted) |
| `GET /api/firmware` | `firmware_list` (per file `devices`: `id`, `name` of the devices it is provided for; `installed`: names of the devices running it; `changelog` flag), `store_size`, `free_space` |
| `GET /api/firmware/{name}/changelog` | `firmware_changelog` (stored changelog of this file, no request) |
| `POST /api/firmware/upload` | `stage_upload_part` (octet-stream, ≤ 64 MiB in all, streamed; parts ≤ 8 MiB with `X-Upload-Total`, `X-Upload-Offset`, `X-Upload-Transfer` – `part_headers`) |
| `POST /api/firmware/export` | `prepare_export` (generated password returned once, token, `expires_in`, counts incl. `backups` and `native_backups` (device backups only); empty store and too little free space refused here) |
| `GET /api/firmware/export/{token}` | `build_export` → ZIP stream (single use; temporary file deleted after sending) |
| `POST /api/firmware/import` | `stage_import_part` (octet-stream, ≤ `import_max_mb` in all, parts like the upload) |
| `POST /api/firmware/import/check` · `/confirm` · `/cancel` | `check_import` (`token`, `password`) · `confirm_import` (`acknowledged` required) · `cancel_import` |
| `POST /api/first-start/skip` | `skip_first_start` |
| `POST /api/schedules` · `/api/schedules/{sid}` | `create_schedule` · `update_schedule` (all user fields, `timetable.validate`; answer: the schedule as in the state) |
| `POST /api/schedules/{sid}/delete` · `/run` | `delete_schedule` · `reserve_schedule_run` + `run_schedule_now` in the background (both `confirm`; unknown ID 404, run not possible 409 by `run_blocker`) |
| `POST /api/firmware/upload/confirm` · `/cancel` | `confirm_upload` · `cancel_upload` |
| `GET /api/firmware/{name}/download` | file response |
| `POST /api/firmware/{name}/delete` | `delete_firmware` (`confirm` + `acknowledged`; also an unknown file of the folder) |
| `GET /api/backups` | `backups_view` (`{rev, keep, totals, warning, devices, orphans, keys_stored}`; per device `native`: device backup possible true/false/unknown; per backup `kind` and `key` – a stored key can be shown, never the key) |
| `POST /api/devices/{id}/backup` | `backup_now` (one device, answer: the new backup) |
| `POST /api/devices/{id}/after-update/seen` | `after_update_seen` ("Seen" in the comparison after an update; 409 without one) |
| `POST /api/backups/run` · `/run/clear` | `reserve_backup_run` (by `backup_run_blocker`; `devices`: "all" or IDs; `type`: `app` (default) or `native`) + `run_backups` in the background · `clear_backup_run` |
| `POST /api/backups/run/keys` | `take_run_keys`: keys of the device backups of the finished run (`{keys: [{id, device, key}]}`), handed out once; `Cache-Control: no-store`, never logged |
| `POST /api/backups/keys` | `stored_backup_keys` ("Show stored keys" of the store export: `{keys: [{id, device, at, key}]}` by device name, newest first; empty while keys are not stored; logged with the count only); `Cache-Control: no-store` |
| `POST /api/backups/{bid}/key` | `show_backup_key` ("Show key" while keys are stored; `{key}`; logged without the key); `Cache-Control: no-store` |
| `POST /api/backups/{bid}/keep` · `/delete` | `keep_backup` (`kept`) · `delete_backup` (`confirm`) |
| `POST /api/backups/{bid}/preview` | `preview_restore` (reads the device, changes nothing; `target`: device ID to restore to – a device backup also another listed device of its model; a device backup's answer lists `targets`; without `target` a refusal of its own device comes as `refusal` instead of an error) |
| `POST /api/backups/{bid}/restore` · `/api/backups/restore/clear` | `reserve_restore` (`parts`, `confirm`, `network_acknowledged`; a device backup: `erase_acknowledged`, `key` unless stored, `target`) + `run_restore` in the background (progress in the state field `restore`) · `clear_restore` |
| `POST /api/backups/{bid}/download` · `GET /api/backups/download/{token}` | `prepare_backup_download` (generated password returned once, token, `expires_in`; a device backup: the device's ZIP, no password, `kind`, `key` = a key is stored) · `take_backup_download` (single use) |
| `POST /api/devices/{id}/backups/import` | `stage_backup_import` (octet-stream, ≤ `backup_store.MAX_FILE`) |
| `POST /api/devices/{id}/default-config` | `reserve_default_config` (`confirm`, `acknowledged`, `password` unless stored; 409 by `default_config_blocker`, option off, removed or unsupported device, status not known; a typed `password` wins over the stored one; 400 for a password the rule of the device passwords refuses (`credentials.validate_password`: 1–128 characters, no control characters) or a malformed `client`; `client`: random ID of the browser (32 hex digits), kept in `default_config_job` – only that browser opens the result by itself) + `run_default_config` in the background (`{started: true}`; progress in `default_config_job`); `Cache-Control: no-store`, the password never in an answer or the log |
| `POST /api/devices/{id}/default-config/remove` | `remove_default_config` (`confirm`, `password` unless stored; no restart; answer `{default_config}` as in the state; device error → 409); `Cache-Control: no-store` |
| `POST /api/default-config/clear` | `clear_default_config_job` (closes a finished result) |
| `POST /api/backups/import/check` · `/confirm` · `/cancel` | `check_backup_import` (`token`, `password`) · `confirm_backup_import` · `cancel_backup_import` |
| `GET /api/logs` | `events.list` |
| `POST /api/logs/{id}/delete` · `/api/logs/clear` | `events.remove` · `events.clear` (`confirm`) |
| `GET` · `POST /api/settings` | `read_host_port`, `options_view` (+ `installed_versions`, `host_port`, `host_port_known`) · `save_options` + restart, none if only `app_options.NO_RESTART` options changed (answer `restarting`; `host_port`: checked free, set via `POST /addons/self/options` `network`) |
| `POST /api/settings/connection-test` | `run_connection_test` (`device`: ID or null = automatic; one test at a time, else 409; answer: the result as in `connection_test`) |
| `GET /api/settings/app-page` | `app_page` (link to the app page, changelog) |
| `GET /static/…` | `start.js` (loader), `app.js`, `i18n-<code>.js`, `style.css` (immutable cache with `?v=`) |

Download server (port 8098): `GET|HEAD /<sha256>.<zip|bin|gbl>` → `may_download`,
`record_download` (GET only); a GET of the installing device from its own address (`download_owner`, taken before the
transfer) that sent the whole file (`CountedFile`: 200, or 206 up to the last byte; HEAD, 304, partial ranges and
disconnects never) → `record_served` (`served_ok`, `last_download`); `GET|HEAD /connection-test/<32 hex>` → `test_fetched` (only the
running test's token, from its device, GET once; answer: a short text, never a file; else 404).
