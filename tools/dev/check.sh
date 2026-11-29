#!/bin/sh
# Workspace helper (not shipped): all checks in the efficient order, fastest first;
# stops at the first failing step. Usage (repository root):
#   tools/dev/check.sh            lint + type check + UI lint + build check + all backend tests
#   tools/dev/check.sh ui         ... + UI quick matrix and feature suites
#   tools/dev/check.sh full       ... + full UI matrix, all feature viewports and the layout gate (final gate)
#   tools/dev/check.sh build      rebuild app/static from ui-src first, then as default
# Uses the installed pytest/ruff/playwright and, offline, the helpers next to this
# file (pinned wheels, asyncio shim if pytest-asyncio is missing, esbuild stand-in).
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DEV="$ROOT/tools/dev"
cd "$ROOT"
MODE=${1:-tests}
# The real npx for ESLint (the esbuild stand-in below runs esbuild only)
NPX=$(command -v npx || true)
# ESLint version of the UI check (pinned like esbuild in tools/build_ui.py; update on purpose)
ESLINT="eslint@10.14.0"
# Offline: use the local esbuild through the npx stand-in when it is installed
[ -x "${ESBUILD_BIN:-/opt/npm-tools/node_modules/esbuild/bin/esbuild}" ] && export PATH="$DEV/bin:$PATH"
PYTEST_PLUGIN=""
python3 -c "import pytest_asyncio" 2>/dev/null || PYTEST_PLUGIN="-p asyncio_shim"

step() { printf '== %s\n' "$1"; }
if [ "$MODE" = "build" ]; then
  step "build UI"; python3 tools/build_ui.py; MODE=tests
fi
step "ruff"
# Rules per directory: pyproject.toml (app: full set, tests/tools/qa: F and B)
ruff check shelly_firmware_manager/app tests tools qa
step "mypy"
# Strict type check of the app (pyproject.toml); needs mypy (not in the bundled wheels)
if command -v mypy >/dev/null 2>&1; then
  "$DEV/run.sh" mypy
else
  echo "SKIPPED: mypy not installed (pip install mypy) – required for a release"
fi
step "eslint"
# Lint of the UI sources (rules: tools/dev/eslint.config.mjs); local only: skipped without
# Node and in the CI (the GitHub runners have Node, the CI stays without npm)
if [ -n "$CI" ]; then
  echo "SKIPPED: ESLint runs locally only"
elif [ -z "$NPX" ]; then
  echo "SKIPPED: Node/npx not installed – ESLint not run"
elif ! "$NPX" --yes "$ESLINT" --version >/dev/null 2>&1; then
  echo "SKIPPED: $ESLINT not available (offline and not cached) – ESLint not run"
else
  "$NPX" --yes "$ESLINT" --config tools/dev/eslint.config.mjs --max-warnings 0 ui-src/js
fi
step "build check"; python3 tools/build_ui.py --check
step "version"
python3 - <<'PY'
import re, pathlib
cfg = re.search(r'^version: "([^"]+)"', pathlib.Path("shelly_firmware_manager/config.yaml").read_text(), re.M).group(1)
code = re.search(r'^VERSION = "([^"]+)"', pathlib.Path("shelly_firmware_manager/app/main.py").read_text(), re.M).group(1)
assert cfg == code, f"config.yaml {cfg} != main.py {code}"
print(f"{cfg} (config.yaml = main.py)")
PY
step "pytest"
"$DEV/run.sh" python3 -m pytest $PYTEST_PLUGIN tests -q -p no:cacheprovider
case "$MODE" in
  ui) step "UI quick"; "$DEV/run.sh" python3 qa/run_ui.py quick ${2:+"$2"} ;;
  full) step "UI full"; "$DEV/run.sh" python3 qa/run_ui.py full ${2:+"$2"} ;;
esac
step "all checks passed"
