# Test report 3.15.0

Final release 3.15.0 on branch `release-3.15.0` (base: `main` = `v3.14.2`), after
3.15.0-rc1 to rc6, all tested live through the beta channel, and a code review of rc5
whose findings went into rc6. Changes after rc6: version, merged changelog section, docs
(three Troubleshooting rows, feature list in both READMEs, UI name "Reload device info"),
one unused ESLint global removed, README screenshot of the Devices tab.

## Scope

| Area | Change |
|---|---|
| Device backups | complete backups made by Shellys with firmware 2.2.0 or newer (`Sys.CreateBackup`, restart, download in blocks), chosen per "Back up now", single device and schedule; app backup as fallback; parallel runs 1 to 5 |
| Keys | key shown once with copy buttons and kept in memory until confirmed as saved; option to store keys sealed ("Show key", schedules of device backups); switching it off deletes them and pauses those schedules |
| Restore | check list, key, manifest check (model, app, backup ID), upload in blocks that halve on HTTP 413, result confirmed only after a restart seen in the uptime; also to another listed Shelly of the same model |
| Default configuration | save, replace and remove the setup a factory reset restores (`Sys.CreateDefaultConfig`), optional sealed passwords, "Default config" mark and details row |
| Export and import | "Export/Import firmware" and "Export/Import backups" as separate sealed ZIP files; older exports import into both |
| Another Shelly at the address | check, reload, restore, password dialog, settings, restart, Wi-Fi signal and backups refuse a Shelly with another MAC or generation before any password is sent |
| Robustness | time limits for the update WebSocket, backup runs and changelog pages; damaged files in `/data` no longer stop the app; reading limits for imports and device backups |
| Devices | Action column icons chosen and ordered in the column head (desktop); "Not committed" (-109) offers Restart & install |

## Results

| Check | Result |
|---|---|
| `tools/dev/check.sh full`: ruff, mypy --strict, ESLint, build check, version 3.15.0, pytest, UI, layout gate | passed in one run (6 min): 1260 pytest; ui_test 214/214; ui_features 1842/1842; layout gate 42/42 |
| Branch coverage (`coverage run --branch`, app modules) | 94 % (11084 statements, 3610 branches); lowest: `web_firmware.py` 85 %, `store_transfer.py` 87 %, `main.py` 89 %; changed in this version: `manager_backups.py` 91 %, `shelly_backup.py` 93 %, `manager_transfer.py` 93 %, `shelly.py` 93 %, `manager_schedules.py` 92 %, `manager_checks.py` 95 %, `manager_core.py` 97 %, `changelog.py` 97 %, `web_backups.py` 99 % |
| CVE check | 2026-12-04: PyPI lists no known vulnerability for the ten pinned packages (all 15 hashes and wheels match the release files; idna 3.21 is newer than the pinned 3.20, no advisory); base image digest unchanged (`c5ba3dee…f6dd89`), 3.12.16-alpine3.24 is the newest 3.12 alpine tag; `requirements.txt`, `wheels/` and `Dockerfile` unchanged since 3.14.2; the UI has no third-party packages |
| Docs check (seven points) | changelog bullets match `DOCS.md` (added: Troubleshooting rows for a backup without key and for a device backup above 2 MB; Reload device info in the "Another Shelly" row); options agree in the code, Settings tab and Configuration section (four new options); feature list identical in both READMEs (device backups and default configuration added); minimum HA 2026.10 and architectures agree; Credits table matches `requirements.txt`; 143 relative links and anchors resolve; section order of `DOCS.md` and fixed content of `README.md` unchanged |
| Screenshots | set of the release kept outside the repository (all tabs, dialogs and widths of the UI checks); `docs/images/devices-desktop.png` replaced (icon in the head of the Action column), the other images show no visible change |

## Live tests through the beta channel

- rc1 to rc6 tested in Home Assistant by the maintainer (2026-12-02 to 2026-12-04), device
  backups, restore and default configuration on Shellys with firmware 2.2; the findings
  of rc1 and rc4 were fixed in the next RC; rc6 passed without findings.
- The changes after rc6 are texts, one screenshot and one ESLint setting (no app code).

## Not tested here

- Real Home Assistant / Ingress / Supervisor, real Shelly hardware, non-Chromium browsers;
  pytest ran on Python 3.13 without the C extensions of aiohttp and its helpers.
- Not seen live: device backups and default configurations on models other than those of
  the maintainer's live tests, and more than one device backed up at the same time.
