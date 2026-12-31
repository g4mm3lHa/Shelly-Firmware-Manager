#!/bin/sh
# Workspace helper (not shipped): all checks in the efficient order, fastest first;
# stops at the first failing step. Usage (repository root):
#   tools/dev/check.sh            lint + type check + UI lint + build check + all backend tests
#   tools/dev/check.sh ui         ... + UI quick matrix and feature suites
#   tools/dev/check.sh full       ... + full UI matrix, all feature viewports and the layout gate (final gate);
#                                 the backend tests also measure the branch coverage of the app modules
#   tools/dev/check.sh changed [REF]   only what changed since REF (default: HEAD, so everything not
#                                 committed): lint of these files, type check, build check and the test
#                                 files of the changed modules (docs/CODEMAP.md); while working only,
#                                 never a green stamp
#   tools/dev/check.sh build      rebuild app/static from ui-src first, then as default
#   tools/dev/check.sh ui|full [shots-dir] [--suite NAME ...] [--jobs N]   options of qa/run_ui.py
#   tools/dev/check.sh --force ...   run even if the working tree was already reported green
# Uses the installed pytest/ruff/playwright and, offline, the helpers next to this
# file (pinned wheels, asyncio shim if pytest-asyncio is missing, esbuild stand-in).
# pytest runs in PYTEST_WORKERS parallel processes (pytest-xdist; default 4, 0 = one process).
# Green stamp: a run that passes without a skipped step records the hash of the working
# tree (committed and uncommitted files, as `git rev-parse HEAD^{tree}` gives it for a
# clean tree) and its stage in SFM_GREEN_STAMPS (default: .git/sfm-green); a later run of
# the same or a lower stage (tests < ui < full) on that tree is skipped.
# A run in which tools/dev/run.sh used the host's cryptography instead of the pinned one
# (pip offline) counts that as a skipped step: no green stamp.
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DEV="$ROOT/tools/dev"
cd "$ROOT"
FORCE=0
case "${1:-}" in -f|--force) FORCE=1; shift ;; esac
MODE=${1:-tests}
[ $# -gt 0 ] && shift
# Remaining arguments go to qa/run_ui.py (ui and full only)
case "$MODE" in tests|build) [ $# -eq 0 ] || { echo "check.sh $MODE takes no further argument"; exit 2; } ;;
  changed) [ $# -le 1 ] || { echo "check.sh changed takes one commit at most"; exit 2; } ;;
  ui|full) ;; *) echo "unknown stage: $MODE (tests, changed, build, ui, full)"; exit 2 ;; esac
# Parallel pytest processes (pytest-xdist from tools/dev/wheels; 0 = one process)
PYTEST_WORKERS=${PYTEST_WORKERS:-4}
# The real npx for ESLint (the esbuild stand-in below runs esbuild only)
NPX=$(command -v npx || true)
# ESLint version of the UI check (pinned like esbuild in tools/build_ui.py; update on purpose)
ESLINT="eslint@10.14.0"
# Version of the coverage measurement of the stage full (update on purpose)
COVERAGE="7.18.1"
# Offline: use the local esbuild through the npx stand-in when it is installed
[ -x "${ESBUILD_BIN:-/opt/npm-tools/node_modules/esbuild/bin/esbuild}" ] && export PATH="$DEV/bin:$PATH"
PYTEST_PLUGIN=""
python3 -c "import pytest_asyncio" 2>/dev/null || PYTEST_PLUGIN="-p asyncio_shim"

# Temporary files of this run (index copy of tree_hash, fallback report of run.sh),
# removed on every exit, also on an interrupt
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
trap 'exit 130' INT HUP TERM
# run.sh appends a line here when it falls back to the host's cryptography
export SFM_RUN_REPORT="$WORK/run-report"

step() { printf '== %s\n' "$1"; }
# Steps that were skipped (no green stamp then)
SKIPPED=""
skipped() { echo "SKIPPED: $1"; SKIPPED="$SKIPPED $2"; }

# ---- Checks (each one step; the stages below choose them)
# Rules per directory: pyproject.toml (app: full set, tests/tools/qa: F and B)
run_ruff() { step "ruff"; ruff check "$@"; }
# Strict type check of the app (pyproject.toml); needs mypy (not in the bundled wheels)
run_mypy() {
  step "mypy"
  if command -v mypy >/dev/null 2>&1; then
    "$DEV/run.sh" mypy
  else
    skipped "mypy not installed (pip install mypy) – required for a release" mypy
  fi
}
# Lint of the UI sources (rules: tools/dev/eslint.config.mjs); local only: skipped without
# Node and in the CI (the GitHub runners have Node, the CI stays without npm)
run_eslint() {
  step "eslint"
  if [ -n "$CI" ]; then
    skipped "ESLint runs locally only" eslint
  elif [ -z "$NPX" ]; then
    skipped "Node/npx not installed – ESLint not run" eslint
  elif ! "$NPX" --yes "$ESLINT" --version >/dev/null 2>&1; then
    skipped "$ESLINT not available (offline and not cached) – ESLint not run" eslint
  else
    "$NPX" --yes "$ESLINT" --config tools/dev/eslint.config.mjs --max-warnings 0 "$@"
  fi
}
# app/static against ui-src: hash of the sources and, with esbuild, every byte of a new build
run_build_check() {
  step "build check"
  python3 tools/build_ui.py --check >"$WORK/build-check" || { cat "$WORK/build-check"; return 1; }
  cat "$WORK/build-check"
  if grep -q '^content not compared' "$WORK/build-check"; then
    skipped "built UI files not compared with a new build" build-content
  fi
}
run_version() {
  step "version"
  python3 - <<'PY'
import re, pathlib
cfg = re.search(r'^version: "([^"]+)"', pathlib.Path("shelly_firmware_manager/config.yaml").read_text(), re.M).group(1)
code = re.search(r'^VERSION = "([^"]+)"', pathlib.Path("shelly_firmware_manager/app/main.py").read_text(), re.M).group(1)
assert cfg == code, f"config.yaml {cfg} != main.py {code}"
print(f"{cfg} (config.yaml = main.py)")
PY
}
run_pytest() {
  step "pytest"
  "$DEV/run.sh" python3 -m pytest $PYTEST_PLUGIN "$@" -q -p no:cacheprovider -n "$PYTEST_WORKERS"
}
# All backend tests with the branch coverage of the app modules, in one run. coverage is
# installed once per version and Python with pip into .devdeps-native/ (gitignored). A
# sitecustomize module on the path starts the measurement in every process of the run, the
# parallel ones included.
run_pytest_coverage() {
  cov="$ROOT/.devdeps-native/coverage-$COVERAGE-$(python3 -I -c 'import sys; print(sys.implementation.cache_tag)')"
  if [ ! -d "$cov" ]; then
    mkdir -p "$ROOT/.devdeps-native"
    if python3 -I -m pip install --quiet --disable-pip-version-check --no-deps --only-binary=:all: \
         --retries 1 --timeout 15 --target "$WORK/coverage" "coverage==$COVERAGE" >/dev/null 2>&1; then
      mv "$WORK/coverage" "$cov"
    else
      skipped "coverage $COVERAGE not installed (pip offline?) – branch coverage not measured" coverage
      run_pytest tests
      return
    fi
  fi
  mkdir -p "$WORK/measure"
  printf 'import coverage\n\ncoverage.process_startup()\n' >"$WORK/measure/sitecustomize.py"
  printf '[run]\nbranch = true\nparallel = true\nsource = %s\ndata_file = %s\n[report]\nsort = cover\n' \
    "$ROOT/shelly_firmware_manager/app" "$WORK/measure/data" >"$WORK/measure/rc"
  (
    export COVERAGE_PROCESS_START="$WORK/measure/rc" PYTHONPATH="$WORK/measure:$cov${PYTHONPATH:+:$PYTHONPATH}"
    run_pytest tests
  )
  step "branch coverage (app modules, lowest first)"
  PYTHONPATH="$cov" python3 -m coverage combine --quiet --rcfile="$WORK/measure/rc"
  PYTHONPATH="$cov" python3 -m coverage report --rcfile="$WORK/measure/rc"
}

# ---- Changed files only: no green stamp, neither read nor written
if [ "$MODE" = "changed" ]; then
  REF=${1:-HEAD}
  FILES=$(python3 "$DEV/changed.py" all "$REF")
  PYTHON=$(python3 "$DEV/changed.py" python "$REF")
  SCRIPTS=$(python3 "$DEV/changed.py" js "$REF")
  TESTS=$(python3 "$DEV/changed.py" tests "$REF")
  step "changed since $REF: $(printf '%s\n' "$FILES" | grep -c . || true) files"
  # The file lists are split into one argument per file on purpose (no spaces in file names)
  # shellcheck disable=SC2086
  {
    if [ -n "$PYTHON" ]; then run_ruff $PYTHON; fi
    case "$PYTHON" in *shelly_firmware_manager/app/*) run_mypy ;; esac
    if [ -n "$SCRIPTS" ]; then run_eslint $SCRIPTS; fi
    case "$FILES" in *ui-src/*|*app/static/*) run_build_check ;; esac
    run_version
    if [ -n "$TESTS" ]; then echo "tests:" $TESTS; run_pytest $TESTS; fi
  }
  step "checks of the changed files passed (no green stamp: run check.sh before a commit)"
  exit 0
fi

# ---- Green stamp
# Hash of the working tree: the index copied to a temporary file, every change and every
# untracked file that is not ignored added to the copy, then written as a tree (the real
# index stays untouched). Empty outside a git work tree. The copy lies in $WORK, so the
# trap removes it also when the run is interrupted during the hash.
tree_hash() {
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  idx="$WORK/index"
  rm -f "$idx"
  cp "$(git rev-parse --git-path index)" "$idx" 2>/dev/null || rm -f "$idx"
  GIT_INDEX_FILE=$idx git add -A >/dev/null 2>&1 && GIT_INDEX_FILE=$idx git write-tree
  rm -f "$idx"
}
# Rank of a stage: a green run of a higher stage covers the lower ones
rank() { case "$1" in full) echo 3 ;; ui) echo 2 ;; *) echo 1 ;; esac; }
STAMPS=${SFM_GREEN_STAMPS:-$(git rev-parse --git-path sfm-green 2>/dev/null || true)}
# A run of single UI suites only stamps the backend stage
STAMP_MODE=$MODE
case " $* " in *" --suite "*|*" --suite="*) STAMP_MODE=tests ;; esac
TREE=$(tree_hash)
if [ $FORCE = 0 ] && [ -n "$TREE" ] && [ -f "$STAMPS" ]; then
  want=$(rank "$MODE")
  while read -r tree stage _rest; do
    if [ "$tree" = "$TREE" ] && [ "$(rank "$stage")" -ge "$want" ]; then
      step "working tree $TREE already green ($stage): run skipped (--force runs it)"
      exit 0
    fi
  done < "$STAMPS"
fi

if [ "$MODE" = "build" ]; then
  step "build UI"; python3 tools/build_ui.py; MODE=tests; STAMP_MODE=tests
  TREE=$(tree_hash)
fi
run_ruff shelly_firmware_manager/app tests tools qa
run_mypy
run_eslint ui-src
run_build_check
run_version
if [ "$MODE" = "full" ]; then run_pytest_coverage; else run_pytest tests; fi
case "$MODE" in
  ui) step "UI quick"; "$DEV/run.sh" python3 qa/run_ui.py quick "$@" ;;
  full) step "UI full"; "$DEV/run.sh" python3 qa/run_ui.py full "$@" ;;
esac
# The tests ran against the host's cryptography, not the pinned version (pip offline)
if [ -s "$SFM_RUN_REPORT" ]; then
  skipped "pinned cryptography not installed: $(tail -n 1 "$SFM_RUN_REPORT")" native
fi
step "all checks passed"
if [ -z "$TREE" ] || [ -z "$STAMPS" ]; then
  :
elif [ -n "$SKIPPED" ]; then
  echo "no green stamp: skipped step(s)$SKIPPED"
elif [ "$(tree_hash)" != "$TREE" ]; then
  echo "no green stamp: the working tree changed during the run"
else
  echo "$TREE $STAMP_MODE $(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$STAMPS"
  echo "green stamp: $TREE ($STAMP_MODE)"
fi
