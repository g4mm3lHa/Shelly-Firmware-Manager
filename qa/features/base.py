"""Shared helpers and constants of the feature suites (qa/ui_features.py). Not part of the app."""

import io
import json
import sys
import time
import zipfile

from common import demo_url

# Demo servers of the suites by slot (port = SFM_DEMO_BASE + slot, see qa/common.py)
IDLE, MISSING, FEATURES, FIRST, PUBLIC, BACKUPS = (demo_url(slot) for slot in (1, 4, 5, 6, 7, 8))
OVERFLOW_JS = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
# The tab strip: per tab [left, right, label cut, active] (rounded), whether the strip scrolls
# sideways and the box of the strip (left, right) – the strip scrolls where its tabs do not fit (phones)
TAB_STRIP_JS = """() => { const strip = document.querySelector('.tabs'), b = strip.getBoundingClientRect();
  return {tabs: [...strip.querySelectorAll('.tab')].map(t => { const r = t.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.right), t.scrollWidth > t.clientWidth, t.classList.contains('active')]; }),
    scrolls: strip.scrollWidth > strip.clientWidth, box: [Math.round(b.left), Math.round(b.right)]}; }"""
results = []  # (suite: name, ok, detail)
SUITE = [""]  # name of the running suite (prefix of the result names)
FULL = "--full" in sys.argv  # final gate: all viewports


def wait_until(predicate, timeout=5.0):
    """Poll predicate every 50 ms until it is true; returns its last result (no fixed
    waits: a check fails only if the state is not reached within timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() > deadline:
            return result
        time.sleep(0.05)


def ui_frame(page, embedded):
    """The frame of the app: the iframe of the HA-like wrapper or the page itself."""
    return page.wait_for_selector("iframe").content_frame() if embedded else page


def refresh_state(page, f):
    """Make the app request /api/state now (as on returning to the tab) and wait for the
    answer and the re-render."""
    with page.expect_response("**/api/state"):
        f.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(100)  # render after the answer (same task queue, no event to wait for)


def tabs_fit(info, width, count=6):
    """True if the tab strip read by TAB_STRIP_JS has count tabs with whole labels, the active
    tab lies inside the visible part of the strip and inside the viewport, and tabs outside the
    viewport occur only while the strip scrolls sideways."""
    tabs, (left, right) = info["tabs"], info["box"]
    active = [t for t in tabs if t[3]]
    inside = all(t[0] >= 0 and t[1] <= width for t in tabs)
    return (len(tabs) == count and not any(t[2] for t in tabs) and len(active) == 1
            and left - 1 <= active[0][0] and active[0][1] <= right + 1 and active[0][0] >= -1 and active[0][1] <= width + 1
            and (inside or info["scrolls"]))


def check(name, ok, detail=""):
    """Record one check."""
    results.append((f"{SUITE[0]}: {name}", bool(ok), detail))


def open_page(browser, base, width, scheme, embedded, ignore=(), init=None):
    """New page on the demo; returns (context, page, frame, errors). HTTP errors of
    URLs containing one of ignore (expected refusals) are not counted; init: script run
    in every frame before the page (e.g. a stored language choice)."""
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme, has_touch=width <= 700)
    if init:
        ctx.add_init_script(init)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e, errs=errors: errs.append(str(e)))
    page.on("response", lambda r, errs=errors: errs.append(f"HTTP {r.status} {r.url}")
            if r.status >= 400 and not r.url.endswith("/favicon.ico") and not any(i in r.url for i in ignore)
            else None)
    page.on("console", lambda m, errs=errors: errs.append(m.text)
            if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
    page.goto(base + ("/wrap" if embedded else "/ui/"))
    frame = ui_frame(page, embedded)
    frame.wait_for_selector("#dev-cards table")
    return ctx, page, frame, errors


def firmware_zip():
    """Upload test file: ZIP with a manifest naming Plus1 1.1.0."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"name": "Plus1", "build_id": "20240101-000000/1.1.0-gabc"}))
        archive.writestr("app.bin", b"\x01" * 20000)
    return buf.getvalue()


def menu_items(f, name):
    """Open the row menu of a device; returns [(text, disabled)]."""
    button = f.locator(f'button[aria-label="Actions for {name}"]').first
    # Scroll first and let the scroll event pass: it closes the menu, so one delivered after
    # the click (the browser sends it with the next frame) would close the menu again
    button.scroll_into_view_if_needed()
    getattr(f, "page", f).wait_for_timeout(300)  # f is a frame (embedded) or the page
    button.click()
    f.wait_for_selector("#rowmenu button")
    return f.evaluate("() => [...document.querySelectorAll('#rowmenu button')].map(b => [b.textContent, b.disabled])")


def dialog(f):
    """Title, body text and buttons [(text, disabled)] of the open dialog."""
    return f.evaluate("""() => ({title: document.getElementById('dlg-title').textContent,
      body: document.getElementById('dlg-body').innerText,
      buttons: [...document.querySelectorAll('#dlg-btns button')].map(b => [b.textContent, b.disabled])})""")


def tip_text(f):
    """Text of the shown tooltip, None if hidden."""
    return f.evaluate("() => { const t = document.getElementById('tip'); return t.hidden ? null : t.textContent; }")


def filter_entries(f, view):
    """Entries of the filter popover of a tab (devices, firmware, logs) without opening
    it: [(label, count, checked)]; the area tool of the Devices tab is not part of it."""
    return f.evaluate("""view => [...document.querySelectorAll(
      `#view-${view} .tool:has(> .tool-btn[aria-label^="Filter"]) .filter-item`)].map(b =>
      [b.firstChild.textContent, b.lastChild.textContent, b.getAttribute('aria-checked') === 'true'])""", view)


def pick_filter(f, view, label):
    """Choose a filter in the popover of a tab (opens it, clicks the entry, closes it)."""
    tool = f.locator(f'#view-{view} .tool-btn[aria-label^="Filter"]')
    if not f.locator(f"#view-{view} .tool.open .filter-item").count():
        tool.click()
    f.locator(f"#view-{view} .filter-item", has=f.locator(f'span:text-is("{label}")')).click()
    tool.click()   # a second click on the icon closes the popover
