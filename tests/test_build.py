"""The shipped minified UI files must be built from the current readable sources."""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import build_ui


def test_static_files_are_current():
    """app/static/{start.js,app.js,i18n-<code>.js,style.css} match ui-src (run tools/build_ui.py otherwise)."""
    assert [n for n in build_ui.FILES if not build_ui.is_current(n)] == []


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
    r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b"
    r"|\bdocument\s*\.\s*write(?:ln)?\b"
    r"|\beval\s*\("
    r"|\bnew\s+Function\s*\("
    r"|\bset(?:Timeout|Interval)\s*\(\s*[\"'`]"
)


def test_ui_sources_build_no_html_from_text():
    """No innerHTML/outerHTML/insertAdjacentHTML, document.write, eval, new Function or
    string timers in the UI sources (ui-src/start.js and ui-src/js, dictionaries included)."""
    root = Path(__file__).resolve().parents[1] / "ui-src"
    hits = [
        f"{path.relative_to(root)}:{n}: {line.strip()}"
        for path in sorted(root.rglob("*.js"))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if UNSAFE_DOM.search(line)
    ]
    assert hits == []


def test_package_layer_is_the_same_in_every_build():
    """The packages come directly on the base image and with fixed file times, so an app update does not load them again."""
    dockerfile = (Path(__file__).resolve().parents[1] / "shelly_firmware_manager" / "Dockerfile").read_text()
    packages, runtime = re.split(r"^FROM (?!.* AS deps$).*$", dockerfile, maxsplit=1, flags=re.M)
    steps = [line.split()[0] for line in runtime.splitlines() if re.match(r"(?:RUN|COPY|ADD|WORKDIR)\b", line)]
    assert steps[0] == "COPY" and runtime.index("COPY --from=deps /deps /deps") < runtime.index("\nRUN ")
    assert "--no-compile" in packages and "find /deps -exec touch -h -d " in packages
