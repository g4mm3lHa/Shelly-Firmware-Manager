# Test report 3.16.0

Final release 3.16.0 on branch `release-3.16.0` (base: `main` = `v3.15.5`), after
3.16.0-rc1 to rc4, tested live through the beta channel, and a code review of the whole
version diff (0 high, 3 medium findings, all fixed). Changes after rc4: a setting whose
write got no answer is read back; a full check waits for a running certificate run; a
password that could not be stored is a warning at its device; the Device settings dialog
is locked while its run works; **Set default config** opens an existing run; time limit
for the confirmation of the Home Assistant events; order of the translated server texts;
docs, code map, merged changelog section, README screenshots.

## Scope

| Area | Change |
|---|---|
| Device settings | one setting (NTP server, Eco mode, Cloud, Bluetooth, Websocket debug log, Access point off) on multiple devices, read back per device, one log entry per run |
| HTTPS certificate | set up on multiple devices, one after the other, own key and certificate each |
| Default configuration | **Set default config** on multiple devices; firmware 2.2.2: a dropped function is named, stored password kept |
| Home Assistant | optional sensors (updates, last check, busy) and the event `shelly_firmware_manager_check` |
| Devices | action icons chosen in the Settings tab; popups read only the setting they show; a device is reserved while its settings are written |
| Installation | restart waits tolerate a lost answer and a sign-in block; back to HTTP only after a confirmed removal |
| Packages | none new or changed; package layer of the image identical in every build |

## Results

| Check | Result |
|---|---|
| `tools/dev/check.sh full`: ruff, mypy --strict, ESLint, build check, version 3.16.0, pytest, UI, layout gate | all steps passed, nothing skipped; 1785 pytest passed; ui_test 214/214; ui_features 2397/2397; layout gate 42/42 |
| Branch coverage (`coverage run --branch`, app modules) | 94 % (13350 statements, 4338 branches); lowest: `web_firmware.py` 87 %, `store_transfer.py` 87 %, `shelly_cloud.py` 91 %; changed in this version: `manager_devices.py` 96 %, `manager_installs.py` 95 %, `manager_checks.py` 96 %, `manager_core.py` 97 %, `manager_backups.py` 92 %, `shelly.py` 94 %, `main.py` 92 %, `ha_sensors.py` 97 % |
| CVE check | 2026-12-27: OSV lists no known vulnerability for the 13 pinned packages; base image digest unchanged (`c5ba3dee…f6dd89`), no 3.12.17 image tag published; the UI has no third-party packages |
| Docs check (seven points) | changelog bullets match `DOCS.md` (added: log entries of both runs, device reserved during a settings write, SHA-256 of a certificate sent before an error, password not stored); options agree in the code, Settings tab and Configuration section; feature list identical in both READMEs; minimum HA 2026.10 and architectures agree; Credits table matches `requirements.txt`; 154 relative links and anchors resolve; section order of `DOCS.md` and fixed content of `README.md` unchanged |
| Clean-up | no unused exports in `ui-src/js`, no version marks; one stale name in the code map and one comment corrected |
| Screenshots | set of the release kept outside the repository; `devices-desktop.png`, `backups-phone.png` and `base-colours.png` replaced in `docs/images/`, the installation dialog is unchanged |

## Live tests through the beta channel

- rc1 to rc4 tested in Home Assistant by the maintainer (2026-12-19 to 2026-12-26); the
  findings of rc1 to rc3 were fixed in the next RC, rc4 passed without findings.
- The changes after rc4 are covered by automated tests only, not tested live.

## Not tested here

- Real Home Assistant / Ingress / Supervisor, container build, real Shelly hardware,
  non-Chromium browsers.
- Not seen live: a lost answer to a settings write, a full check that waits for a
  certificate run, a password store that fails; the package layer on aarch64.
