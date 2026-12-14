# Test report 3.15.5

Final release 3.15.5 on branch `release-3.15.5` (base: `main` = `v3.15.3`), after
3.15.5-rc1 to rc4, tested live through the beta channel, and a code review of the whole
version diff (0 high, 0 medium findings). 3.15.4 (import of a device backup) was not
published on its own and is part of this version. Changes after rc4: the yellow
"Not used" HTTPS state only while **Set up HTTPS certificate** is offered, tests for
three uncovered paths, docs and German text corrections, code map, merged changelog
section, README screenshot of the Devices tab.

## Scope

| Area | Change |
|---|---|
| HTTPS certificate | set up, replace and remove a certificate made by the app (EC P-256, self-signed, `Shelly.PutHTTPServerCert`/`PutHTTPServerKey`), pinned without the trust dialog only when the Shelly presents exactly the created one; key only in memory |
| HTTPS action | new action icon and row menu entry with a popup (Trusted, review, "Not used", Not set up, Not available); TLS handshake on port 443 at each check of a Shelly reached over HTTP (nothing sent) |
| Installation | "Not committed" (-109): one restart and the command again; restart before the update when the Shelly requires it; check again after every restart |
| Devices | card "Recently Updated"; Try again at a new address takes it over and starts the check |
| Device backups | **Import backup** takes a device backup (ZIP) of a Shelly of the same model, optional key; listed as "Uploaded"; its restore never counts as the same device |
| Packages | new: `cryptography` 51.0.1 with `cffi` 2.1.1 and `pycparser` 3.12 (hash-pinned wheels) |

## Results

| Check | Result |
|---|---|
| `tools/dev/check.sh full`: ruff, mypy --strict, ESLint, build check, version 3.15.5, pytest, UI, layout gate | ruff, mypy, ESLint, build and version passed; 1584 pytest passed; ui_test 214/214; layout gate 42/42; ui_features: one suite (`download_url_suggestion`) timed out waiting for the Settings tab under the load of the parallel groups, which stopped the rest of its group. Re-run of that group alone (full mode): `download_url_suggestion` 19/19, `setting_help` 97/97, `schedules` 154/154, `firmware_store` 1339/1339; other groups 610/610. ui_features 2219/2219 in total |
| Last changes | comments in two test files and the code map after the full run: `check.sh build` green (1584 pytest) |
| Branch coverage (`coverage run --branch`, app modules) | 94 % (12535 statements, 4068 branches); lowest: `web_firmware.py` 87 %, `store_transfer.py` 87 %, `main.py` 90 %; changed in this version: `manager_installs.py` 95 %, `manager_checks.py` 95 %, `manager_core.py` 97 %, `manager_backups.py` 92 %, `shelly.py` 94 %, `device_cert.py` 100 %, `web_backups.py` 100 %, `web_ui.py` 100 % |
| CVE check | 2026-12-14: OSV lists no known vulnerability for the 13 pinned packages (incl. cryptography 51.0.1, cffi 2.1.1, pycparser 3.12); base image digest unchanged (`c5ba3dee…f6dd89`), no 3.12.17 alpine tag published; the UI has no third-party packages |
| Docs check (seven points) | changelog bullets match `DOCS.md` (corrected: Try again, removal without restart row, refused key, set up with an own certificate, replacing a factory certificate); options agree in the code, Settings tab and Configuration section; feature list identical in both READMEs; minimum HA 2026.10 and architectures agree; Credits table matches `requirements.txt` (cffi, cryptography, pycparser); all relative links and anchors resolve; section order of `DOCS.md` and fixed content of `README.md` unchanged |
| Clean-up | no unused exports in `ui-src/js`; version and issue marks removed from three test docstrings; one stale constant name in the code map corrected |
| Screenshots | set of the release kept outside the repository; `docs/images/devices-desktop.png` replaced (HTTPS action icon in the Action column), the other images show no visible change |

## Live tests through the beta channel

- rc1 to rc4 tested in Home Assistant by the maintainer (2026-12-13 to 2026-12-14): HTTPS
  set up, replace and remove, the HTTPS action and popup, the restart paths of the
  installation, the device ZIP import; the findings of rc1 and rc2 were fixed in the
  next RC, rc3 and rc4 passed without findings.
- The changes after rc4 are one UI condition (the yellow state needs the set-up offer,
  covered by a UI check), tests, texts and one screenshot.

## Not tested here

- Real Home Assistant / Ingress / Supervisor, real Shelly hardware, non-Chromium browsers;
  pytest ran on the host Python without the C extensions of aiohttp and its helpers.
- Not seen live: HTTPS set up on models other than those of the maintainer's live tests,
  a refused key after an accepted certificate, a removal whose restart fails.
