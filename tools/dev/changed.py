#!/usr/bin/env python3
"""Workspace helper (not shipped): what `tools/dev/check.sh changed` has to look at.

  python3 tools/dev/changed.py KIND [REF]

Lists the files that differ between the commit REF (default HEAD) and the working tree,
new files included and deleted ones left out, one per line. KIND:
  python  changed Python files (for ruff)
  js      changed UI sources (for ESLint)
  tests   test files to run: the changed ones and those docs/CODEMAP.md names behind the
          arrow of a changed app module, or "tests" (all) after a change that no single test
          file covers (fixtures, packages, a module without an arrow)
  all     every changed file
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = "shelly_firmware_manager/app/"
# Every test file (pytest argument) after a change that no single test file covers
ALL_TESTS = "tests"
# Test file of the texts the server sends: it reads all app modules and UI sources
TEXTS_TEST = "tests/test_i18n.py"
# Changed path (start of it) -> test files, for files that are no app module
OTHER = {
    "ui-src/": ("tests/test_build.py", TEXTS_TEST),
    f"{APP}static/": ("tests/test_build.py", "tests/test_web.py"),
    "tools/build_ui.py": ("tests/test_build.py",),
    "shelly_firmware_manager/Dockerfile": ("tests/test_build.py",),
    "shelly_firmware_manager/config.yaml": ("tests/test_options.py",),
    "shelly_firmware_manager/translations/": ("tests/test_options.py",),
    "shelly_firmware_manager/requirements.txt": (ALL_TESTS,),
    "shelly_firmware_manager/wheels/": (ALL_TESTS,),
    "pyproject.toml": (ALL_TESTS,),
}


def git(*args):
    """Output of a git command in the repository, as a list of names (zero-terminated)."""
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True)
    return [name for name in result.stdout.split("\0") if name]


def changed_files(ref):
    """Files that differ from ref: changed, added and untracked ones (sorted); second value: also the deleted ones."""
    names = {*git("diff", "--name-only", "--no-renames", "-z", ref, "--"), *git("ls-files", "--others", "--exclude-standard", "-z")}
    return sorted(name for name in names if (ROOT / name).is_file()), sorted(names)


def module_tests():
    """App module -> its test files, read from the module list of docs/CODEMAP.md
    ("- `module.py`[, `module.py` ...] (n): purpose → `test_file.py`, ...")."""
    tests = {}
    for line in (ROOT / "docs" / "CODEMAP.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("- `") and "→" in line:
            names = re.findall(r"`(\w+\.py)`", line.split(": ", 1)[0])
            found = [f"tests/{name}" for name in re.findall(r"`(test_\w+\.py)`", line.rsplit("→", 1)[1])]
            tests.update({name: found for name in names if found})
    return tests


def tests_for(names):
    """Test files to run after a change of the named files (all: ["tests"])."""
    known, chosen = module_tests(), set()
    for name in names:
        if name.startswith("tests/"):
            # a test file itself; fixtures, helpers and case lists are used by several
            chosen.add(name if re.fullmatch(r"tests/test_\w+\.py", name) else ALL_TESTS)
        elif name.startswith(APP) and name.endswith(".py"):
            chosen.update([TEXTS_TEST, *known.get(name.removeprefix(APP), [ALL_TESTS])])
        else:
            chosen.update(test for start, files in OTHER.items() if name.startswith(start) for test in files)
    if ALL_TESTS in chosen:
        return [ALL_TESTS]
    return sorted(name for name in chosen if (ROOT / name).is_file())


def main():
    """Print the list of the asked kind."""
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in ("python", "js", "tests", "all"):
        raise SystemExit(__doc__)
    kind, ref = sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else "HEAD"
    files, names = changed_files(ref)
    if kind == "python":
        files = [name for name in files if name.endswith(".py")]
    elif kind == "js":
        files = [name for name in files if name.startswith("ui-src/") and name.endswith(".js")]
    elif kind == "tests":
        files = tests_for(names)
    print("\n".join(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
