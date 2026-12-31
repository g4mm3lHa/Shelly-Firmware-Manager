# tools/dev – workspace helpers (not part of the app)

Only `shelly_firmware_manager/` is built into the image; nothing here is shipped.

| File | Purpose |
|---|---|
| `check.sh [--force] [tests\|changed [REF]\|ui\|full\|build] [shots-dir] [--suite NAME ...] [--jobs N]` | all checks in the efficient order: ruff → mypy (if installed; required for a release) → ESLint of `ui-src` (local only: skipped in the CI, without Node and while the pinned version cannot be fetched offline) → build check (hash of the sources, then every byte of `app/static` against a new build; without the pinned esbuild, as in the CI, only the hash, counted as the skipped step `build-content`) → version match (config.yaml = main.py) → pytest in `PYTEST_WORKERS` parallel processes (pytest-xdist, default 4, 0 = one process) → UI (`ui`: quick, `full`: final gate; further arguments go to `qa/run_ui.py`: shots folder, `--suite` for single suites, `--jobs` for the parallel groups); `build` rebuilds `app/static` first. `full` runs the backend tests with the branch coverage of the app modules (coverage, pinned in `check.sh`, installed once with pip into `.devdeps-native/`; table with the lowest module first; not installable: the tests run without it, skipped step `coverage`). `changed [REF]` looks only at what differs from the commit REF (default HEAD: everything not committed): ruff and ESLint for these files, mypy after an app change, build check after a UI change, version match and the test files of the changed modules (`changed.py`); for the time while working, it neither reads nor writes a green stamp. The host cryptography fallback of `run.sh` counts as the skipped step `native`; temporary files are removed on exit. Green stamp: a run that passes without a skipped step records the hash of the working tree (committed and uncommitted files; for a clean tree `git rev-parse HEAD^{tree}`) and its stage in `SFM_GREEN_STAMPS` (default `.git/sfm-green`); a later run of the same or a lower stage (tests < ui < full) on that tree stops at once, `--force` runs it anyway; a run of single UI suites stamps the backend stage only |
| `changed.py python\|js\|tests\|all [REF]` | file lists of `check.sh changed`: changed files, and the test files that `docs/CODEMAP.md` names for a changed app module (`tests` = all after a change of fixtures, packages or a module without a test file there) |
| `requirements-ci.txt` | check tools of the CI workflow and everything they need, pinned with the hash of the wheel for the runner (Python 3.12, Linux x86_64); update on purpose |
| `run.sh <cmd>` | runs a command with the pinned dependencies from the bundled wheels (each extracted once per version to `.devdeps/`, pure-Python mode, no install) and the test helpers of `wheels/`; a new version first removes the files of the old one (its `RECORD`); cryptography and cffi (no pure-Python fallback) are installed once per pinned version for the host Python with pip into `.devdeps-native/` (needs network; searched before `.devdeps/`, copies of them in `.devdeps/` are removed). When pip fails (offline), a cryptography and cffi the host Python already imports are used instead (a message names the version; pip is tried again after 10 minutes, stamp `.devdeps-native/<tag>.failed`); without them the command does not run (exit 1). The setup runs under a lock (`flock`, else a lock directory holding a file named after the PID, taken over once that process is gone; waits up to 600 s), so parallel calls do not unpack the same files twice. With `SFM_RUN_REPORT=<file>` set, `run.sh` writes a line to that file when it uses the host cryptography fallback |
| `wheels/` | pinned test helpers, pure Python: pytest-xdist 3.8.0 and its dependency execnet 2.1.2 (parallel pytest of `check.sh`; extracted by `run.sh` like the app wheels; update on purpose) |
| `asyncio_shim.py` | stand-in for pytest-asyncio's auto mode where it is not installed (`-p asyncio_shim`, used by `check.sh` automatically; the CI workflow installs the real pytest-asyncio) |
| `image_test.py <image>` | start test of a built image (needs Docker): starts it like the Supervisor without Home Assistant and checks start, both servers, C extensions, precompiled bytecode, no pip, clean stop, no error in the log; the Images workflow runs it between build and push |
| `mockup.py new\|sheet` | UI mockups in one command: `new DIR` makes a scratch copy of HEAD; after changing `ui-src` there, `sheet OUT.png LABEL=DIR [...] [--shot NAME=STEPS]` builds every copy, captures 1440 / 412 / 360 embedded (3 captures at a time) and writes one labelled contact sheet (only look at that sheet) |
| `symbols.py [module] [-g text] [-c]` | lists classes, functions and constants of the backend modules with line number and first docstring line, read from the source (always current; replaces name lists in the code map) |
| `bump.py X.Y.Z[-rcN]` | sets the version in `config.yaml` and `app/main.py`; for a release candidate it also puts an empty block "Changes in rcN" on top of the changelog section of the version (texts are written by hand) |
| `eslint.config.mjs` | ESLint rules of the UI sources (recommended set, strict comparisons, no `innerHTML`/`srcdoc`/`DOMParser`/`eval`, no `setAttribute("href")`; browser globals listed by hand, so `npx --yes eslint@<version>` needs no further package); the version is pinned in `check.sh` |
| `bin/npx` | offline stand-in for `npx --yes esbuild@0.28.2`: runs a local esbuild of exactly that version (`ESBUILD_BIN` overrides the path) |

Typical use (repository root):

```
tools/dev/check.sh changed    # while working: only the changed files and their tests, no green stamp
tools/dev/check.sh            # after any backend change (seconds)
tools/dev/check.sh build      # after a ui-src change: rebuild, then check
tools/dev/check.sh ui         # after a UI change: + quick UI matrix and feature checks
tools/dev/check.sh ui --suite backups   # ... only the named UI suite(s)
tools/dev/check.sh full       # final gate: + full UI matrix, all feature viewports and the layout gate
```

Limits of the offline mode: Python of the host instead of 3.12.16 and no C
extensions of aiohttp/yarl/multidict/frozenlist/propcache (same versions otherwise).
The UI checks need Playwright for Python and a Chromium; `qa/common.py` finds it
(`SFM_CHROME` overrides).
