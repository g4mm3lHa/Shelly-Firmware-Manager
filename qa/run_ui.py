"""Start the demo servers, run the UI checks, stop the demos – one command.

Usage (repository root): python qa/run_ui.py [quick|full] [shots-dir] [--suite NAME ...] [--jobs N]
  quick (default, per UI change): ui_test.py quick matrix + ui_features.py
  full  (final gate):             ui_test.py --full + ui_features.py --full + capture.py --gate
  --suite NAME  run only this suite (repeatable): ui_test, a suite of ui_features.py or
                gate (full only); default: every suite of the mode
  --jobs N      parallel groups (default 3; 1 = all suites one after the other)
The suites are split into the groups by their usual run time (SECONDS). Every group runs
its suites in the documented order (ui_test, then the order of ui_features.py) against its
own set of demos on its own base port (SFM_DEMO_BASE, see qa/common.py). A base port is
held for the whole run and passed over when it or one of its demo ports is taken (a demo
left running, another run at the same time), so parallel runs do not disturb each other.
The demos run with the same interpreter and environment (tools/dev/run.sh sets the
pinned dependencies). Prints one result line per suite; exit code 1 if any failed.
A feature suite that breaks off (an exception instead of a failed check) does not end its group;
when all groups are done it is repeated once, alone and with new demos, and shown as a repeat. Its
result is then the one of the repeat; checks that failed before it broke off stay failures."""

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "shelly_firmware_manager" / "app"
# Demos by slot (port = base + slot). Slot 8: the backups suite (it stores, deletes and restores
# backups) and the backup export/import of store_transfer (it stores no backup: the file holds the stored ones)
DEMOS = {1: "idle", 2: "busy", 4: "missing", 5: "features", 6: "first", 7: "public", 8: "features"}
# First base port of the demos (the next ones in steps of BASE_STEP)
BASE_FIRST = 8800
# Distance between two base ports (room for the slots 1–8)
BASE_STEP = 100
# Usual run time of a suite in seconds (quick mode, 4 cores); only balances the groups,
# a suite not named here counts SECONDS_DEFAULT
SECONDS = {"ui_test": 16, "download_url_hint": 4, "setting_help": 7, "download_url_notice": 5,
           "download_url_suggestion": 3, "schedules": 5, "log_kinds": 2, "firmware_store_phone": 65,
           "firmware_store_desktop": 86, "store_transfer": 49, "backups": 60, "device_settings": 30, "gate": 60}
# Weight of a suite without a measured run time
SECONDS_DEFAULT = 10
# Parallel groups by default (more groups than cores slow every group down)
JOBS_DEFAULT = 3
# Seconds a demo may take to end after the terminate signal before it is killed
STOP_TIMEOUT_S = 10


def feature_suites(asked):
    """Names of the ui_features.py suites in their documented order (read from the runner itself,
    so a new suite is never left out) and the asked suites, a name for several ones replaced."""
    sys.path.insert(0, str(ROOT / "qa"))
    import ui_features  # needs Playwright: imported only when the checks run

    return list(ui_features.SUITES), ui_features.expand(asked)


def port_taken(port):
    """True if something accepts connections on the local port."""
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def claim_base(start):
    """First free base port from start on; returns (base, claim socket). The claim socket is bound
    to the base port itself and held until the end of the run: another run cannot bind it and moves
    on. A base is free when it can be bound and none of its demo ports accepts connections."""
    for base in range(start, 65536 - BASE_STEP, BASE_STEP):
        claim = socket.socket()
        try:
            claim.bind(("127.0.0.1", base))
        except OSError:
            claim.close()
            continue
        if not any(port_taken(base + slot) for slot in DEMOS):
            return base, claim
        claim.close()
    raise SystemExit("no free base port for the demos")


def wait_for(port, timeout=30):
    """Wait until a demo accepts connections on port."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_taken(port):
            return
        time.sleep(0.2)
    raise SystemExit(f"demo on port {port} did not start")


def split(suites, jobs):
    """Split the suites into at most jobs groups of similar run time (longest suite first into the
    group with the least time so far); every group keeps the order of suites."""
    groups = [[] for _ in range(min(jobs, len(suites)))]
    totals = [0] * len(groups)
    for name in sorted(suites, key=lambda n: -SECONDS.get(n, SECONDS_DEFAULT)):
        i = totals.index(min(totals))
        groups[i].append(name)
        totals[i] += SECONDS.get(name, SECONDS_DEFAULT)
    return [sorted(group, key=suites.index) for group in groups]


def crash_lines(script, output):
    """A qa script that crashed (exit code without a FAIL line): its whole output is written to a file
    under /tmp; returns the lines to show – the path of that file, the traceback lines of the qa
    scripts (each "File .../qa/..." line with the source line after it) and the exception at the end."""
    with tempfile.NamedTemporaryFile("w", prefix=f"sfm-qa-{Path(script).stem}-", suffix=".log", dir="/tmp",
                                     delete=False, encoding="utf-8") as file:
        file.write(output)
    lines = output.rstrip().splitlines()
    qa_dir = f"{os.sep}qa{os.sep}"
    shown = [f"CRASH – full output: {file.name}"]
    for i, line in enumerate(lines):
        if line.lstrip().startswith("File ") and qa_dir in line:
            shown += lines[i:i + 2]  # where in qa/ and its source line
    exception = next((line for line in reversed(lines) if line.strip() and not line.startswith(" ")), None)
    if exception is not None:
        shown.append(exception)
    return shown


def run(script, args, env):
    """Run one qa script; returns (failed, suites that broke off, lines to show). A crash (crash_lines)
    shows the file with the whole output, the traceback lines of qa/ and the exception. Not failed:
    only suites that broke off ("CRASH <suite>: ..." of ui_features.py), their repeat decides."""
    proc = subprocess.run([sys.executable, str(ROOT / "qa" / script), *args], capture_output=True, text=True, env=env)
    output = proc.stdout + proc.stderr
    lines = output.strip().splitlines()
    shown = [line for line in lines if line.startswith(("FAIL", "CRASH ")) or " passed" in line]
    broken = [line.split()[1].rstrip(":") for line in lines if line.startswith("CRASH ")]
    failed_check = any(line.startswith("FAIL") for line in shown)
    if broken or (proc.returncode and not failed_check):
        shown += crash_lines(script, output)
    return proc.returncode != 0 and (failed_check or not broken), broken, [line[:300] for line in shown]


class Group:
    """One group of suites with its own demos; run() executes them one after the other."""

    # One group prints its result lines at a time
    print_lock = threading.Lock()

    def __init__(self, title, suites, mode, shots):
        self.title, self.suites, self.mode, self.shots = title, suites, mode, shots
        self.base = self.claim = None
        self.procs = []
        self.failed = False
        self.broken = []  # suites that broke off
        self.report = []  # result lines, printed when the group is done

    def start(self, start):
        """Claim a base port from start on and start the demos (none for the gate alone); returns the
        next base port to try."""
        if self.suites == ["gate"]:
            return start
        self.base, self.claim = claim_base(start)
        self.procs = [subprocess.Popen([sys.executable, str(ROOT / "qa" / "demo.py"), str(APP), str(self.base + slot),
                                        scenario], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                      for slot, scenario in DEMOS.items()]
        return self.base + BASE_STEP

    def run(self):
        """Wait for the demos, run the scripts of the group, print the result lines when done."""
        started = time.monotonic()
        env = dict(os.environ)
        if self.base is not None:
            env["SFM_DEMO_BASE"] = str(self.base)
        full = ["--full"] if self.mode == "full" else []
        scripts = []
        if "ui_test" in self.suites:
            scripts.append(("ui_test.py", [self.shots, *full]))
        features = [s for s in self.suites if s not in ("ui_test", "gate")]
        if features:  # one process (one browser) for all feature suites of the group
            scripts.append(("ui_features.py", [self.shots, *full, *features]))
        if "gate" in self.suites:  # own demo on a free port
            scripts.append(("capture.py", [str(Path(self.shots) / "gate"), "--gate"]))
        try:
            for slot in DEMOS if self.base is not None else ():
                wait_for(self.base + slot)
            for script, args in scripts:
                failed, broken, shown = run(script, args, env)
                self.failed |= failed
                self.broken += broken
                self.report += [script] + ["    " + line for line in shown]
        except SystemExit as exc:  # a demo did not start
            self.failed = True
            self.report.append(f"    FAIL {exc}")
        except Exception as exc:  # reported as a failure of the group, never lost in the thread
            self.failed = True
            self.report.append(f"    FAIL {type(exc).__name__}: {exc}")
        where = f", demos {self.base + 1}–{self.base + 8}" if self.base is not None else ""
        self.report.insert(0, f"{self.title}: {' '.join(self.suites)} ({time.monotonic() - started:.0f} s{where})")
        with self.print_lock:
            print("\n".join(self.report), flush=True)

    def stop(self):
        """Stop the demos and free the base port. A demo that does not end within
        STOP_TIMEOUT_S after the terminate signal is killed, so a hanging demo neither
        aborts the run nor leaves the base port claimed."""
        for proc in self.procs:
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self.claim:
            self.claim.close()


def repeat(name, mode, shots):
    """Run a suite that broke off once more, alone and with new demos; returns True if it passed."""
    group = Group("repeat", [name], mode, shots)
    try:
        group.start(BASE_FIRST)
        group.run()
    finally:
        group.stop()
    return not group.failed and not group.broken


def main():
    """Split the suites of the mode into groups, run the groups in parallel, stop the demos."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="?", default="quick", choices=("quick", "full"))
    ap.add_argument("shots", nargs="?", default="")
    ap.add_argument("--suite", action="append", default=[])
    ap.add_argument("--jobs", type=int, default=JOBS_DEFAULT)
    args = ap.parse_args()
    features, asked = feature_suites(args.suite)
    known = ["ui_test", *features] + (["gate"] if args.mode == "full" else [])
    unknown = [s for s in asked if s not in known]
    if unknown:
        raise SystemExit(f"unknown suite: {', '.join(unknown)} (suites: {', '.join(known)})")
    suites = [s for s in known if s in asked] if asked else known
    # An empty argument (e.g. from a shell wrapper) also means: temporary folder, never the current directory
    shots = args.shots or tempfile.mkdtemp(prefix="sfm-shots-")
    groups = [Group(f"group {i + 1}", g, args.mode, shots) for i, g in enumerate(split(suites, max(1, args.jobs)))]
    started = time.monotonic()
    try:
        base = BASE_FIRST
        for group in groups:
            base = group.start(base)
        threads = [threading.Thread(target=group.run) for group in groups]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        for group in groups:
            group.stop()
    failed = any(group.failed for group in groups)
    repeated = [name for group in groups for name in group.broken]
    for name in repeated:
        failed |= not repeat(name, args.mode, shots)
    print(f"screenshots: {shots}")
    note = f", repeated: {', '.join(repeated)}" if repeated else ""
    print(f"UI checks {'FAILED' if failed else 'passed'} ({time.monotonic() - started:.0f} s{note})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
