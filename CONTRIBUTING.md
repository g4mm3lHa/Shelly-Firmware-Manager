# Contributing

Thank you for your interest in the Firmware Manager for Shelly.

## Bugs and feature requests

Please use the [issue forms](https://github.com/g4mm3lHa/Shelly-Firmware-Manager/issues/new/choose).
Security problems are reported privately – see [`SECURITY.md`](SECURITY.md).

## Pull requests

Pull requests are welcome **after the change was agreed on in an issue**. Please open
or pick an issue first and wait for an answer before you start; this avoids work on
changes that do not fit the project.

Rules of the project:

- **Local only.** The app connects only to Shelly devices in the private network, to
  the Shelly servers below `shelly.cloud` and to Home Assistant. No other outbound
  connection, no CDN, no fonts or scripts from the internet, no telemetry.
- **Security is never weakened:** private-address checks, certificate pinning, CSRF
  protection, content security policy, body limits, no redirects, no secrets in the
  API, the state or the logs.
- **Everything in English:** code, comments, UI texts, documentation, commit messages.
- Code is commented and documented; comments describe the current behaviour.
- Dependencies are pinned by hash and bundled as wheels; a new dependency needs a good
  reason and an entry in the credits of `DOCS.md`.
- Every change a user notices gets an entry in
  `shelly_firmware_manager/CHANGELOG.md` and, where needed, in `DOCS.md`.
- All checks pass (see below); new behaviour comes with tests.

## Layout

| Path | Content |
|---|---|
| `shelly_firmware_manager/` | Only what Home Assistant needs: app definition, `README.md`/`DOCS.md`/`CHANGELOG.md` for the app store, Dockerfile, AppArmor profile, pinned wheels, `app/` with the Python sources and the built UI |
| `ui-src/` | UI sources (ES modules in `js/`, `style.css`) |
| `tests/` | Backend tests by area; all network access is mocked |
| `qa/` | UI checks (Playwright), demo servers with fake data, test report of the current release |
| `tools/` | `build_ui.py` and the development helpers in `dev/` |
| `docs/` | Code map (`CODEMAP.md`, `codemap/`), approved UI details (`UI_DECISIONS.md` and `ui/`), images of the README (`images/`) |

Start with `docs/CODEMAP.md`: it maps modules, stored data, API routes and tests; `python3 tools/dev/symbols.py` lists the current classes, functions and constants with line numbers.
`docs/UI_DECISIONS.md` and its parts in `docs/ui/` list UI details that were decided on
purpose – please do not change them without an issue.

## Building and checking

The files in `shelly_firmware_manager/app/static/` (`app.js`, `style.css`) are
generated: `tools/build_ui.py` bundles and minifies `ui-src/` with the pinned esbuild
0.28.2. Never edit them by hand.

One command runs the checks in the efficient order (lint, type check, UI lint, build
check, version match, backend tests, optionally the UI checks against the demo servers):

```
tools/dev/check.sh          # lint + build check + backend tests (seconds)
tools/dev/check.sh build    # rebuild app/static from ui-src first
tools/dev/check.sh changed  # while working: only the changed files and their tests
tools/dev/check.sh ui       # ... + UI quick matrix and feature checks (about two minutes)
tools/dev/check.sh full     # ... + full UI matrix, all feature viewports and the layout gate, and the branch coverage of the app modules
```

`tools/dev/` also works offline with the bundled wheels (see `tools/dev/README.md`).
Tool settings (ruff, mypy, pytest) are in `pyproject.toml`, the ESLint rules of the UI
in `tools/dev/eslint.config.mjs`. The same checks run in the CI workflow on every push
and pull request, except ESLint and the comparison of the built UI files with a new build,
which run locally only (they need Node).

## App image

Home Assistant installs a prebuilt image from `ghcr.io` (the `image` key of
`shelly_firmware_manager/config.yaml`; tag = version). The workflow
`.github/workflows/images.yml` builds it for aarch64 and amd64 on every push to `main`,
`beta` and `release-*`. A version whose image already exists is skipped when the app
content is identical; changed content under the same version is not published either
(the run ends with a warning, not an error) – bump the version. Build and start-test
errors fail the run. **Run workflow** with *force* replaces an image on purpose. The packages
`aarch64-shelly-firmware-manager` and `amd64-shelly-firmware-manager` must be public.
Pull requests from forks build nothing; maintainers push the release branch.
