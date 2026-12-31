"""The shipped minified UI files must be built from the current readable sources."""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import build_ui
import pytest


def test_static_files_are_current():
    """app/static/{start.js,app.js,i18n-<code>.js,style.css} match ui-src (run tools/build_ui.py otherwise)."""
    assert [n for n in build_ui.FILES if not build_ui.is_current(n)] == []


def test_static_files_hold_what_the_sources_build():
    """The whole content of app/static equals a new build, not only the hash in the first line. Skipped without the
    pinned esbuild on this machine (tools/build_ui.py --check does the same and may fetch it)."""
    if [n for n in build_ui.FILES if not build_ui.is_current(n)]:
        pytest.skip("outdated: reported by test_static_files_are_current")
    if not build_ui.esbuild_available(offline=True):
        pytest.skip(f"{build_ui.ESBUILD} not on this machine")
    assert build_ui.altered() == []


def test_a_changed_output_is_found(tmp_path, monkeypatch):
    """A file whose first line still names the current sources but whose content was changed is reported."""
    monkeypatch.setattr(build_ui, "OUT", tmp_path)
    monkeypatch.setattr(build_ui, "bundle", lambda name: (build_ui.header(name) + "code;\n").encode())
    for name in build_ui.FILES:
        build_ui.build(name)
    assert build_ui.altered() == []
    with (tmp_path / "app.js").open("a", encoding="utf-8") as file:
        file.write("more;\n")
    assert build_ui.is_current("app.js") and build_ui.altered() == ["app.js"]


def test_index_references_versioned_assets():
    """index.html loads the assets with a version placeholder for cache busting."""
    html = (build_ui.OUT / "index.html").read_text()
    assert 'static/start.js?v=__ASSET_VERSION__"' in html
    assert 'static/style.css?v=__ASSET_VERSION__"' in html


def test_every_dictionary_is_built():
    """Each dictionary of ui-src/js is an output of its own, none is bundled into app.js."""
    assert build_ui.DICTIONARIES and all(n in build_ui.FILES for n in build_ui.DICTIONARIES)
    assert not set(build_ui.DICTIONARIES) & {p.name for p in build_ui.sources("app.js")}


# HTML as text and code from text never reach the page: the UI builds the DOM with
# el/box and textContent only (security rule of ui-src/js/core.js). A text search, it
# finds the usual forms, not a deliberate way around it.
UNSAFE_DOM = re.compile(
    r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML|srcdoc)\b"
    r"|\bDOMParser\b"
    r"|\bsetAttribute\s*\(\s*[\"'`](?:href|srcdoc)[\"'`]"
    r"|\bdocument\s*\.\s*write(?:ln)?\b"
    r"|\beval\s*\("
    r"|\bnew\s+Function\s*\("
    r"|\bset(?:Timeout|Interval)\s*\(\s*[\"'`]"
)


def test_ui_sources_build_no_html_from_text():
    """No innerHTML/outerHTML/insertAdjacentHTML/srcdoc, DOMParser, href as attribute text,
    document.write, eval, new Function or string timers in the UI sources (ui-src/start.js and ui-src/js, dictionaries included)."""
    root = Path(__file__).resolve().parents[1] / "ui-src"
    hits = [
        f"{path.relative_to(root)}:{n}: {line.strip()}"
        for path in sorted(root.rglob("*.js"))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if UNSAFE_DOM.search(line)
    ]
    assert hits == []


# One fixed time for every file and folder of the packages: a literal date, no command or variable
FIXED_TIMES = re.compile(r'find /deps -exec touch -h -d "\d{4}-\d\d-\d\d \d\d:\d\d:\d\d" \{\} \+')


def _stages(dockerfile):
    """Instructions of the two build stages (deps, runtime), one string each: comments left out, continued lines joined."""
    text = re.sub(r"^\s*#.*\n", "", dockerfile, flags=re.M).replace("\\\n", " ")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]
    starts = [n for n, line in enumerate(lines) if line.startswith("FROM ")]
    assert len(starts) == 2 and starts[0] == 0 and lines[0].endswith(" AS deps")
    return lines[: starts[1]], lines[starts[1] :]


def _package_layer_faults(dockerfile):
    """What in the Dockerfile would make the package layer differ between two builds of the same packages."""
    packages, runtime = _stages(dockerfile)
    faults = []
    commands = [c.strip() for c in packages[-1].removeprefix("RUN ").split("&&")]
    if not FIXED_TIMES.fullmatch(commands[-1]):
        faults.append("fixed times are not the last command of the stage deps")
    compiled = commands.index("python3 -m compileall -q /deps") if "python3 -m compileall -q /deps" in commands else 0
    if not compiled or commands[compiled - 1] != commands[-1]:
        faults.append("packages not compiled between two identical settings of the fixed times")
    if "--no-compile" not in commands[0]:
        faults.append("pip compiles before the fixed times are set")
    steps = [line for line in runtime if re.match(r"(?:RUN|COPY|ADD|WORKDIR)\b", line)]
    if steps[0] != "COPY --from=deps /deps /deps":
        faults.append("packages do not come directly on the base image")
    if any("/deps" in line for line in steps[1:]):
        faults.append("a later step changes or compiles the packages")
    return faults


def test_package_steps_of_the_dockerfile_give_a_fixed_layer():
    """The packages are compiled in their own stage, all their files get one literal time as its last command, and they come
    directly on the base image. That the layer is identical in two builds shows only a comparison of its digest."""
    dockerfile = (Path(__file__).resolve().parents[1] / "shelly_firmware_manager" / "Dockerfile").read_text()
    assert _package_layer_faults(dockerfile) == []
    fixed = FIXED_TIMES.search(dockerfile).group()
    for change in (
        dockerfile.replace(fixed, fixed.replace("2026-01-01 00:00:00", "$(date)")),  # another date in every build
        dockerfile.replace("\n# Same pinned base", "RUN touch /deps/new\n\n# Same pinned base"),  # a step after the fixed times
        dockerfile.replace(" \\\n    && python3 -m compileall -q /deps", ""),  # bytecode missing in the package layer
        dockerfile.replace("compileall -q /app", "compileall -q /deps /app"),  # bytecode written in a layer of every build
        dockerfile.replace("COPY --from=deps /deps /deps\n", "").replace("COPY app", "COPY --from=deps /deps /deps\nCOPY app"),
    ):
        assert change != dockerfile and _package_layer_faults(change) != []
