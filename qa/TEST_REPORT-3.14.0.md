# Test report 3.14.0

Final release 3.14.0 on branch `release-3.14.0` (base: `main` = `v3.13.3`), after 3.14.0-rc1
and rc2, both tested live through the beta channel, and a code review of rc2. Changes after
rc2: a Shelly reached over HTTPS without a trusted certificate that switched HTTPS off goes
back to HTTP through the same dialog with a tick; a downgrade is blocked while a certificate
needs a review; trusting a certificate that changed since the dialog read it needs the tick;
pinned connection errors read well; version, merged changelog section, docs, code map,
comments, README screenshots.

## Scope

| Area | Change |
|---|---|
| HTTPS | Shellys that only accept HTTPS reached on port 443, requests and the OTA WebSocket (wss) only with the certificate pinned per device (SHA-256) after confirmation; a changed certificate stops checks, installations, backups and settings; a trusted Shelly never falls back to HTTP; "HTTPS switched off" with the dialog "Back to HTTP?" (tick, same MAC over HTTP) |
| Certificates UI | pulsing status pill, hint line above the list, dialogs "Trust this certificate?", "Certificate changed", "Trust n certificates?", row "Certificate" in the device details, Security strip "Unknown" |
| Gen1 passwords | optional user name stored with the password (default `admin`), kept on a change, reported when the device saves another name |
| Diagnosis | fourth cause of "Not reachable" (gateway ping since firmware 1.7.1), device port in Try again; a complete download from the download server counts as a passed connection test in the installation dialog |
| Fixes | password dialog reads only the mode radios (another mode after "Change password" no longer blocks "Continue") |
| Code | log kinds and switch dialogs each from one description, small helpers in `core.js` (no visible change) |

## Results

| Check | Result |
|---|---|
| `tools/dev/check.sh full`: ruff, mypy --strict, ESLint, build check, version 3.14.0, pytest, UI, layout gate | passed in one run (5 min): 1053 pytest; ui_test 214/214; ui_features 1756/1756; layout gate 42/42 |
| Branch coverage (`coverage run --branch`, app modules) | 93 % (9495 statements, 3188 branches); lowest: `store_transfer.py` 83 %, `main.py` 88 %, `web_firmware.py` 89 %; changed in this version: `device_tls.py` 97 %, `manager_checks.py` 95 %, `manager_core.py` 97 %, `shelly.py` 91 %, `web_devices.py` 94 %, `manager_devices.py` 92 %, `manager_installs.py` 94 %, `credentials.py` 93 %, `download_server.py` 98 % |
| CVE check | 2026-12-02: PyPI lists no known vulnerability for the ten pinned packages (all at their newest version, all 15 hashes match the release files); base image digest unchanged (`c5ba3dee…dd89`), 3.12.16-alpine3.24 is the newest 3.12 alpine tag; `requirements.txt` and `Dockerfile` unchanged since 3.13.3 |
| Docs check (seven points) | changelog bullets match `DOCS.md` (Known limitations: download over plain HTTP tested with Enhanced Security; Try again names port 443; Contents lists the two subsections of Certificate pinning); options unchanged and in agreement; feature list identical in both READMEs; minimum HA 2026.10 and architectures agree; Credits table matches `requirements.txt`; 131 relative links and anchors resolve; section order of `DOCS.md` and fixed content of `README.md` unchanged |
| Screenshots | set of the release kept outside the repository (1440 and 412 px: six tabs and the certificate, password and installation dialogs); `docs/images/` replaced: Devices desktop and base colours (certificate pills and hint line) |

## Live tests through the beta channel

- rc1 (incl. HTTPS with Enhanced Security on a Plug S Gen3) and rc2 tested in Home
  Assistant by the maintainer (2026-12-01 and 2026-12-02); the findings of rc1 were fixed
  in rc2; rc2 passed without findings.
- The changes after rc2 are covered by tests (`test_https_off.py`, certificate trust and
  downgrade blocker tests).

## Not tested here

- Real Home Assistant / Ingress / Supervisor, real Shelly hardware, non-Chromium browsers.
- Not seen live: the pin after an update or restart of a Shelly with a factory certificate
  of firmware 2.0, the Gen1 user name limit of 50 characters, "Back to HTTP?" for a Shelly
  never checked over plain HTTP (no MAC known, stays "not reachable").
