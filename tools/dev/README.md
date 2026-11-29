# tools/dev – workspace helpers (not part of the app)

Only `shelly_firmware_manager/` is built into the image; nothing here is shipped.

| File | Purpose |
|---|---|
| `check.sh [tests\|ui\|full\|build]` | all checks in the efficient order: ruff → mypy (if installed; required for a release) → ESLint of `ui-src/js` (local only: skipped in the CI, without Node and while the pinned version cannot be fetched offline) → build check → version match (config.yaml = main.py) → pytest → UI (`ui`: quick, `full`: final gate); `build` rebuilds `app/static` first |
| `run.sh <cmd>` | runs a command with the pinned dependencies from the bundled wheels (extracted once to `.devdeps/`, pure-Python mode, no install) |
| `asyncio_shim.py` | stand-in for pytest-asyncio's auto mode where it is not installed (`-p asyncio_shim`, used by `check.sh` automatically; the CI workflow installs the real pytest-asyncio) |
| `image_test.py <image>` | start test of a built image (needs Docker): starts it like the Supervisor without Home Assistant and checks start, both servers, C extensions, precompiled bytecode, no pip, clean stop, no error in the log; the Images workflow runs it between build and push |
| `mockup.py new\|sheet` | UI mockups in one command: `new DIR` makes a scratch copy of HEAD; after changing `ui-src` there, `sheet OUT.png LABEL=DIR [...] [--shot NAME=STEPS]` builds every copy, captures 1440 / 412 / 360 embedded and writes one labelled contact sheet (only look at that sheet) |
| `symbols.py [module] [-g text] [-c]` | lists classes, functions and constants of the backend modules with line number and first docstring line, read from the source (always current; replaces name lists in the code map) |
| `bump.py X.Y.Z[-rcN]` | sets the version in `config.yaml` and `app/main.py`; for a release candidate it also puts an empty block "Changes in rcN" on top of the changelog section of the version (texts are written by hand) |
| `eslint.config.mjs` | ESLint rules of the UI sources (recommended set, strict comparisons, no `innerHTML`/`eval`; browser globals listed by hand, so `npx --yes eslint@<version>` needs no further package); the version is pinned in `check.sh` |
| `bin/npx` | offline stand-in for `npx --yes esbuild@0.28.2`: runs a local esbuild of exactly that version (`ESBUILD_BIN` overrides the path) |

Typical use (repository root):

```
tools/dev/check.sh            # after any backend change (seconds)
tools/dev/check.sh build      # after a ui-src change: rebuild, then check
tools/dev/check.sh ui         # after a UI change: + quick UI matrix and feature checks
tools/dev/check.sh full       # final gate: + full UI matrix, all feature viewports and the layout gate
```

Limits of the offline mode: Python of the host instead of 3.12.16 and no C
extensions of aiohttp/yarl/multidict/frozenlist/propcache (same versions otherwise).
The UI checks need Playwright for Python and a Chromium; `qa/common.py` finds it
(`SFM_CHROME` overrides).
