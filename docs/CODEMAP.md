# Code map

Orientation for changes: read this overview first, then only the detail file of the layer
you change (names, not line numbers – search for the function name). All app modules carry
type annotations (`mypy --strict`); device and store entries are plain JSON objects
(`manager_core.Device`, `manager_core.FirmwareMeta`). Keep the overview and the detail
files in sync when modules, stored fields, routes or test files change.

| Detail file | Content | Read when you change |
|---|---|---|
| `docs/codemap/modules.md` | backend modules, the nine manager layers, pitfalls; names and lines: `python3 tools/dev/symbols.py` | `shelly_firmware_manager/app/*.py` |
| `docs/codemap/data.md` | files below `/data` and their fields | stored data |
| `docs/codemap/api.md` | HTTP routes → handlers → manager | `web_*.py` |
| `docs/codemap/ui.md` | UI modules and what they export | `ui-src/` |
| `docs/codemap/tests.md` | what each test file covers, `qa/` scripts, check flow | `tests/`, `qa/` |

## Runtime flow

`main.py` loads `/data/settings.json` (first start: takes over the options the Supervisor kept, `load_settings`) → `Manager(options, session, …)` (loads all
`/data` files) → starts the UI app (port 8099, Ingress only) and the download server
(port 8098) → `run_schedule` sleeps until the next scheduled date (`schedule.py`) and
calls `Manager.scan(automatic=True)`; `run_timetable` starts due scheduled installations
and schedules (`Manager.start_due`, woken early by `timetable_changed`). SIGTERM/SIGINT:
cancel both loops, clean up
both servers in parallel (cancels checks/installations, saves the state), exit 0.

## Backend modules (`shelly_firmware_manager/app/`) – module: purpose → test file

- `main.py`: start, servers, scheduler loop → `test_lifecycle.py`
- `manager_core.py` (1): state, persistence, options, check slots → `test_check.py`, `test_options.py`, `test_state.py`, `test_ha_api.py`
- `manager_store.py` (2): firmware store, downgrade → `test_firmware_store.py`
- `manager_transfer.py` (3): upload, store export/import (firmware), backup export/import, transfers in parts → `test_firmware_store.py`, `test_store_transfer.py`, `test_backups.py`
- `manager_devices.py` (4): device settings, one setting on multiple devices, passwords, device health → `test_device_settings.py`, `test_health.py`
- `manager_backups.py` (5): backups of device settings and device backups (native): store, keys, restore, download, import; default configurations → `test_backups.py`, `test_native_backups.py`, `test_default_config.py`
- `manager_checks.py` (6): full and single checks, offers, device certificates (trust, Back to HTTP, offers and blockers of the certificate actions, probe of HTTPS on at an http Shelly: marker `https_on`) → `test_check.py`, `test_offers.py`, `test_https_off.py`, `test_https_on.py`
- `manager_installs.py` (7): installation, OTA, verification, certificate jobs (set up, replace, remove) and the certificate run on multiple devices → `test_install.py`, `test_device_cert.py`
- `manager_schedules.py` (8): scheduled installations, schedules and their runs → `test_timetable.py`
- `manager.py` (9): `Manager`, `public_state` → `test_web.py`
- `web_ui.py`: Ingress UI + JSON API: CSRF/size middleware, page, state, route table → `test_web.py`, `test_security.py`
- `web_base.py`: shared parts of the handlers: `Handlers`, `json_body`, `confirmed_body` / `unconfirmed` ("Confirmation incomplete"), `guarded`, `translated`, `part_headers` (parts of a transfer), `send_export` (export download), `not_stored` (409 of a file system error without a path), `SECURITY_HEADERS` → `test_web.py`, `test_security.py`
- `web_devices.py`, `web_firmware.py`, `web_backups.py`, `web_schedules.py`, `web_settings.py` (logs and settings): handlers per area → `test_web.py`, `test_security.py`, `test_backups.py`, `test_timetable.py`
- `download_server.py`: LAN download server for the Shellys, address of the connection test → `test_security.py`, `test_diagnosis.py`
- `shelly.py`: device access: errors and text helpers, authentication, requests, settings, OTA WebSocket → `test_device_settings.py`, `test_device_transport.py`, `test_guards.py`
- `shelly_net.py`: device addresses: private networks only, origin pinning, host names → `test_guards.py`, `test_check.py`
- `shelly_cloud.py`: manufacturer servers: offers, changelog pages, firmware downloads → `test_offers.py`, `test_guards.py`, `test_tls.py`
- `store_transfer.py`: export/import archive of the firmware store and of the backups, combined files of earlier versions (pure functions) → `test_store_transfer.py`, `test_backups.py`
- `backup_store.py`: encrypted backup files and their list (no device access) → `test_backups.py`, `test_native_backups.py`
- `shelly_backup.py`: read, compare and restore the settings of one device; device backups (native), default configuration → `test_backups.py`, `test_native_backups.py`, `test_default_config.py`, `test_device_transport.py`
- `schedule.py`: schedule, DST → `test_schedule.py`
- `ha_sensors.py`: sensors in Home Assistant: states and attributes (pure functions) → `test_ha_sensors.py`
- `timetable.py`: schedules and "Install at": validation, next run (pure functions) → `test_timetable.py`
- `app_options.py`: option validation → `test_options.py`
- `events.py`: activity log → `test_state.py`
- `credentials.py`: per-device passwords, keys of device backups, passwords of default configurations → `test_state.py`, `test_native_backups.py`, `test_default_config.py`
- `diagnostics.py`: text of "Details for a bug ticket", masking (pure functions) → `test_diagnosis.py`
- `changelog.py`: changelog pages → `test_changelog.py`, `test_changelog_pages.py`
- `tls.py`: certificate pinning → `test_security.py`, `test_tls.py`
- `device_cert.py`: self-signed EC P-256 certificate for a Shelly (the only module importing `cryptography`) → `test_device_cert.py`
- `device_tls.py`: device certificates: pin registry per https origin, certificate reader (DER issuer/validity) → `test_tls.py`, `test_device_transport.py`, `test_install.py`
- `data_paths.py`: paths below `/data` (read as `data_paths.NAME`)

## UI (`ui-src/js/*.js`, `ui-src/style.css`; built into `app/static/` – never read the build)

`start.js` loader (language, its dictionary, then `app.js`) · `core.js` shared state and
helpers · `lang.js` language choice · `i18n.js` `t()` (`i18n-<lang>.js` texts of de, nl, fr, it,
es, pl, pt; loaded one at a time) · `server-texts.js` translation of server texts · `devices.js` Devices tab · `certificates.js` certificate pill, dialogs, hint line and the set up / replace / remove dialogs of Shellys · `diagnosis.js` connection test,
Getting started, Try again, bug ticket text, comparison after an update · `overview.js`
areas, Security strip, CSV export · `install.js` install and downgrade dialogs ·
`device-settings.js` device dialogs · `firmware.js` Firmware tab · `schedules.js`
Schedules tab · `backups.js` Backups tab and backup dialogs · `default-config.js` marker and dialogs of the default configuration · `logs.js` Logs tab · `app-settings.js` Settings tab · `main.js` entry,
header, tabs, polling.
UI checks: `qa/features/<area>.py` (runner `qa/ui_features.py`), `qa/ui_test.py`; details in
`docs/codemap/tests.md`.

App definition besides `config.yaml`: `apparmor.txt`, `README.md` / `DOCS.md` (app store),
`translations/<lang>.yaml` (hint field `settings` in eight languages). Check flow: `tools/dev/check.sh [tests|changed [REF]|ui|full|build]`; rules of
ruff, mypy and pytest in `pyproject.toml`.
