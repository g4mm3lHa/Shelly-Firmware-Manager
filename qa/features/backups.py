"""Feature suite backups: Backups tab, the "Backups" dialog of a device, restore
(differences, network tick, progress, result), download (also broken off) and import of one backup,
"Back up now", the keys of a run of device backups (failed fetch, Try again, none waiting, the dialog held
until the tick), the three outcomes of a restored device backup, the entry points in the
other tabs, the unread mark of the Logs tab, the page behind an open dialog, the keyboard focus (redraw, row menu, dialog, sorting), the
contrast of coloured text and the six tabs in both languages (demo "features" on 8808,
used by this suite only: its cases store, delete and restore backups)."""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

from playwright.sync_api import Error as PlaywrightError

from features.base import (
    BACKUPS,
    FULL,
    OVERFLOW_JS,
    TAB_STRIP_JS,
    check,
    dialog,
    menu_items,
    open_page,
    refresh_state,
    tabs_fit,
    wait_until,
)

GERMAN = "shelly-firmware-manager:language"  # browser storage key of the language choice (i18n.js)
TABS = ("devices", "firmware", "schedules", "backups", "logs", "settings")
# True if the content of a cell of a device row reaches into the next cell of the same line
CELLS_OVERLAP_JS = """() => [...document.querySelectorAll('#bk-cards .bk-row:not(.bk-head):not(.bk-none)')].some(row => {
  const cells = [...row.querySelectorAll('.bk-c')];
  return cells.some((cell, i) => { const next = cells[i + 1], last = cell.lastElementChild;
    return next && last && cell.getBoundingClientRect().top === next.getBoundingClientRect().top
      && last.getBoundingClientRect().right > next.getBoundingClientRect().left + 1; }); })"""

# The focused node as "TAG|label" (accessible name, else its text)
ACTIVE_JS = """() => { const a = document.activeElement;
  return a ? a.tagName + '|' + (a.getAttribute('aria-label') || a.textContent.trim().slice(0, 60)) : ''; }"""
# True if the first node matching the selector has no line and a background of its own
# (phone tiles: card background or the tint on the tinted card)
TILE_JS = """sel => { const s = getComputedStyle(document.querySelector(sel));
  return s.borderTopStyle === 'none' && s.backgroundColor !== 'rgba(0, 0, 0, 0)'; }"""
# Contrast (WCAG) of the text of the first node matching each selector against the
# background behind it (the nearest opaque one), read from the rendered pixels' colours
CONTRAST_JS = """sels => { const cv = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  const rgba = c => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = c; cv.fillRect(0, 0, 1, 1); return [...cv.getImageData(0, 0, 1, 1).data]; };
  const lum = c => { const [r, g, b] = c.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  return sels.map(sel => { const n = document.querySelector(sel); if (!n) return [sel, null];
    let bg = [255, 255, 255, 255];
    for (let p = n; p; p = p.parentElement) { const c = rgba(getComputedStyle(p).backgroundColor); if (c[3] === 255) { bg = c; break; } }
    const a = lum(rgba(getComputedStyle(n).color)), b = lum(bg);
    return [sel, Math.round((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) * 100) / 100]; }); }"""


def _fulfill(route, **answer):
    """Answer a request; a request the page gave up meanwhile (a newer poll, the route
    removed or the page closed) stays as it is."""
    try:
        route.fulfill(**answer)
    except PlaywrightError as err:
        if "already handled" not in str(err) and "closed" not in str(err):
            raise


def _open_tab(c):
    """The Backups tab with its cards rendered."""
    c.f.locator("#tab-backups").click()
    c.f.wait_for_selector("#bk-cards .card.backups")


def _tab(c):
    """Summary with the lock, both cards, the backups of a device below its row and the
    filter "No backup"."""
    case, f = c.case, c.f
    _open_tab(c)
    summary = f.locator("#bk-summary").inner_text()
    check(f"{case}: summary names backups, devices and the encryption", " backups of " in summary and "Stored encrypted" in summary,
          summary)
    titles = f.locator("#bk-cards .card-head h2").all_inner_texts()
    check(f"{case}: cards Backups and No Backup", len(titles) == 2 and titles[0].startswith("Backups · ")
          and titles[1].startswith("No Backup · "), str(titles))
    first = f.locator("#bk-cards .bk-row:not(.bk-head)").first
    text = first.inner_text()
    check(f"{case}: device row – latest backup, reason and count", "Kitchen light" in text and "Manual" in text
          and " of 10 + 2 kept" in text, text[:200])
    first.locator(".bk-tog").click()
    rows = f.locator("#bk-cards .bk-list .bk-item")
    wait_until(lambda: rows.count() > 1)
    row = rows.nth(rows.count() - 1)
    labels = [b.get_attribute("aria-label") or b.inner_text() for b in row.locator("button").all()]
    check(f"{case}: backup row – Restore, download, keep, delete", len(labels) == 4 and labels[0] == "Restore"
          and labels[1].startswith("Download") and "Kept" in labels[2] and labels[3].startswith("Delete"), str(labels))
    check(f"{case}: kept backup marked", row.locator(".bk-pin").count() == 1, row.inner_text()[:120])
    check(f"{case}: no overflow (backups)", f.evaluate(OVERFLOW_JS) <= 0)
    if c.width <= 700:
        check(f"{case}: phone tiles of the devices without line, own surface", f.evaluate(TILE_JS, "#bk-cards .bk-row:not(.bk-head)"))
    c.page.screenshot(path=c.out / f"{case}-backups.png", full_page=not c.embedded)
    removed = f.locator("#bk-cards .bk-row", has_text="Old plug").first
    check(f"{case}: backups of a device that is no longer listed stay, no new backup",
          "no longer listed" in removed.inner_text() and removed.locator(".bk-btns button").is_disabled())
    none = f.locator("#bk-cards .bk-none")
    reasons = " | ".join(none.locator(".bk-why-none").all_inner_texts())
    check(f"{case}: No Backup names the reason", all(part in reasons for part in (
        "No backup yet.", "its password is not stored", "Battery device", "The last attempt failed")), reasons[:300])
    locked = none.filter(has_text="its password is not stored").first.locator("button")
    check(f"{case}: no backup without the device password", locked.is_disabled())
    first.locator(".bk-tog").click()


def _entry_points(c):
    """Row menu and device details of the Devices tab, the "Backups" dialog of a device,
    the check line of the installation dialog."""
    case, f = c.case, c.f
    f.locator("#tab-devices").click()
    f.wait_for_selector("#dev-cards table")
    items = [text for text, _disabled in menu_items(f, "Kitchen light")]
    check(f"{case}: row menu – Backups after Device password and HTTPS", "Backups" in items
          and items.index("Backups") == items.index("Device password") + 2 == items.index("HTTPS") + 1, str(items))
    f.locator("#rowmenu button", has_text="Device details").click()
    f.wait_for_selector("#dlg-body")
    body = dialog(f)["body"]
    check(f"{case}: device details – section Backups", "BACKUPS" in body.upper() and "Last backup" in body and "Stored" in body,
          body[-200:])
    f.locator("#dlg-body button", has_text="Show backups").click()
    f.wait_for_selector("#dlg .bk-list")
    d = dialog(f)
    check(f"{case}: dialog Backups – pill and buttons", d["title"] == "Backups" and " of 10 stored" in d["body"]
          and [b[0] for b in d["buttons"]] == ["Import backup", "Close", "Back up now"], f"{d['buttons']} {d['body'][:80]}")
    inside = f.evaluate("""() => { const d = document.getElementById('dlg-body'), w = d.getBoundingClientRect();
      return [...d.querySelectorAll('.bk-item button')].every(b => { const r = b.getBoundingClientRect(),
        t = b.closest('.bk-item').querySelector('.bk-date').getBoundingClientRect();
        return r.right <= w.right + 1 && (r.left >= t.right || r.top >= t.bottom); }); }""")
    check(f"{case}: dialog Backups – buttons beside or below the date, inside the dialog", inside)
    c.page.screenshot(path=c.out / f"{case}-backups-device.png")
    f.locator("#dlg-btns button", has_text="Close").click()
    row = f.locator("#dev-cards tr", has_text="Kitchen light").first
    row.scroll_into_view_if_needed()
    row.locator("button.install").click()
    f.wait_for_selector("#dlg-body .prechk")
    lines = f.locator("#dlg-body .prechk > li").all_inner_texts()
    check(f"{case}: installation dialog – check line Backup", any(line.startswith("Backup") for line in lines), str(lines))
    f.locator("#dlg-btns button", has_text="Cancel").click()


def _page_behind_dialog(c):
    """An open dialog: the page behind it does not scroll, a click outside does not
    close it, the dialog itself scrolls; closing gives the page back."""
    case, f, page = c.case, c.f, c.page
    f.locator("#tab-devices").click()
    f.wait_for_selector("#dev-cards table")
    f.evaluate("() => scrollTo(0, 300)")
    menu_items(f, "Kitchen light")
    f.locator("#rowmenu button", has_text="Device details").click()
    f.wait_for_selector("#dlg[open]")
    before = f.evaluate("() => scrollY")
    locked = f.evaluate("() => getComputedStyle(document.documentElement).overflowY")
    box = f.locator("#dlg").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, max(2, box["y"] - 20) if box["y"] > 30 else box["y"] + box["height"] + 10)
    page.mouse.wheel(0, 600)
    page.wait_for_timeout(200)
    check(f"{case}: page behind the dialog does not scroll", locked == "hidden" and f.evaluate("() => scrollY") == before,
          f"{locked} {before} -> {f.evaluate('() => scrollY')}")
    f.evaluate("() => document.getElementById('dlg').dispatchEvent(new MouseEvent('click', {bubbles: true, clientX: 2, clientY: 2}))")
    page.mouse.click(3, 3)
    page.wait_for_timeout(150)
    check(f"{case}: click outside does not close the dialog", f.locator("#dlg[open]").count() == 1)
    scrolls = f.evaluate("""() => { const b = document.getElementById('dlg-body'); b.scrollTop = 9999;
      return b.scrollHeight <= b.clientHeight || b.scrollTop > 0; }""")
    check(f"{case}: the dialog scrolls", scrolls)
    f.locator("#dlg-x").click()
    state_js = "() => [getComputedStyle(document.documentElement).overflowY, document.body.style.paddingRight, scrollY]"
    wait_until(lambda: f.evaluate(state_js)[0] != "hidden")  # the dialog reports its closing in the next task
    freed = f.evaluate(state_js)
    check(f"{case}: page scrolls again after closing", freed[0] != "hidden" and freed[1] == "" and freed[2] == before, str(freed))
    f.evaluate("() => scrollTo(0, 0)")


def _restore(c):
    """Restore of an older backup: differences per part, network settings unticked and
    behind their own confirmation, progress, result and the backup "Before restore"."""
    case, f, page = c.case, c.f, c.page
    _open_tab(c)
    f.locator("#bk-cards .bk-row:not(.bk-head)").first.locator(".bk-tog").click()
    row = f.locator("#bk-cards .bk-list .bk-item", has_text="before rewiring").first
    row.locator("button", has_text="Restore").click()
    f.wait_for_selector("#dlg .bk-parts-list")
    d = dialog(f)
    ticks = f.evaluate("() => [...document.querySelectorAll('#dlg .bk-part input')].map(i => [i.checked, i.disabled])")
    check(f"{case}: restore – checks and parts", d["title"] == "Restore backup?" and "Same device" in d["body"]
          and "Device reachable" in d["body"] and "4 differences" in d["body"], d["body"][:300])
    check(f"{case}: restore – parts ticked, network not, password protection fixed",
          ticks == [[True, False]] * 4 + [[False, False], [False, True]], str(ticks))
    table = f.locator("#dlg table.bk-diff").first.inner_text()
    check(f"{case}: restore – differences with the keys of the Shelly", "sys · device.name" in table and "Kitchen light (new)" in table
          and "On the device" in table and "In the backup" in table, table[:200])
    danger = f.locator("#dlg .warnbox.danger")
    hidden = danger.is_hidden()
    f.locator("#dlg .bk-part input").nth(4).check()
    check(f"{case}: restore – red box with the network settings", hidden and danger.is_visible())
    text = danger.inner_text()
    check(f"{case}: restore – red box names the other Wi-Fi and the password that is not restored",
          "another Wi-Fi (SSID): “Home” instead of “Home-IoT”" in text and "password is not part of the backup" in text, text[-300:])
    f.evaluate("() => document.querySelectorAll('#dlg details').forEach(d => { d.open = true; })")
    fits = f.evaluate("""() => { const b = document.getElementById('dlg-body');
      return b.scrollWidth <= b.clientWidth && [...b.querySelectorAll('table.bk-diff th')].every(h => h.scrollWidth <= h.clientWidth); }""")
    check(f"{case}: restore – differences fit the dialog", fits)
    page.screenshot(path=c.out / f"{case}-restore.png")
    f.locator("#dlg-btns button", has_text="Continue").click()
    f.wait_for_selector("#dlg .bk-sure")
    d = dialog(f)
    check(f"{case}: restore step 2 – changes and Restore behind the network tick", "1 written, 1 removed" in d["body"]
          and "Before restore" in d["body"] and d["buttons"] == [["Back", False], ["Restore", True]], f"{d['buttons']} {d['body'][:200]}")
    f.locator("#dlg .bk-sure input").check()
    f.locator("#dlg-btns button", has_text="Restore").click()
    f.wait_for_selector("#dlg .prechk li.run")
    steps = f.locator("#dlg .prechk > li").all_inner_texts()
    check(f"{case}: restore – progress per step", len(steps) == 7 and steps[0].startswith("Backup “Before restore”")
          and steps[-1].startswith("Reading the settings again"), str(steps))
    page.screenshot(path=c.out / f"{case}-restore-progress.png")
    done = wait_until(lambda: "restored" in dialog(f)["body"], timeout=30)
    d = dialog(f)
    check(f"{case}: restore – result per part", done and d["body"].count("applied and read back") == 5
          and "Before restore" in d["body"], d["body"][:400])
    page.screenshot(path=c.out / f"{case}-restore-result.png")
    f.locator("#dlg-btns button", has_text="Close").click()
    newest = f.locator("#bk-cards .bk-row:not(.bk-head)").first
    wait_until(lambda: "Before restore" in newest.inner_text())
    check(f"{case}: restore – backup “Before restore” is the newest", "Before restore" in newest.inner_text(), newest.inner_text()[:120])
    newest.locator(".bk-tog").click()


def _download_interrupted(c, row):
    """Download of an app backup broken off while it is sent: "Your browser downloads the file …" with
    a spinner while the status answers "sending", then "Transfer interrupted" as an error once the
    link serves no further request (failed); a request broken off while it does ("interrupted") is
    followed by the next one (the download manager of the HA app on Android) up to the success text.
    The demo cannot break a transfer off: the browser does not follow the link and the status route
    stands in."""
    case, f, page = c.case, c.f, c.page
    f.evaluate("""() => { window.__click = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { if (!this.download) window.__click.call(this); }; }""")
    answers = []

    def interrupted(route):
        """Three answers "sending", then the transfer broken off."""
        answers.append(route.request.url)
        state = {"state": "sending", "message": ""} if len(answers) <= 3 else {"state": "failed", "message": "Transfer interrupted"}
        _fulfill(route, status=200, content_type="application/json", body=json.dumps(state))

    page.route("**/api/backups/download/*/status", interrupted)
    row.locator("button").nth(1).click()
    f.wait_for_selector("#dlg .bk-pw")
    f.locator("#dlg .bk-sure input").check()
    f.locator("#dlg-btns button", has_text="Download").click()
    sending = wait_until(lambda: "Your browser downloads the file …" in dialog(f)["body"])
    check(f"{case}: download – sending text with a spinner", sending and f.locator("#dlg-body .progress .spinner").count() == 1,
          dialog(f)["body"][:120])
    shown = wait_until(lambda: "Transfer interrupted" in dialog(f)["body"], 10)
    check(f"{case}: download – broken transfer as an error", shown and f.locator("#dlg-body .msg-error").count() == 1
          and f.locator("#dlg-body .msg-success").count() == 0 and dialog(f)["buttons"] == [["Close", False]], dialog(f)["body"][:160])
    page.screenshot(path=c.out / f"{case}-backup-download-interrupted.png")
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: f.locator("#dlg[open]").count() == 0)
    page.unroute("**/api/backups/download/*/status")
    # The Home Assistant app on Android: its WebView breaks the first request off ("interrupted": the
    # link serves another one), the download manager asks again and gets the file – the dialog waits
    # and shows the success text, no error
    android = []

    def asked_again(route):
        """sending, three times interrupted, sending, then done."""
        android.append(route.request.url)
        n = len(android)
        state = "sending" if n in (1, 5) else "interrupted" if n <= 4 else "done"
        message = "Transfer interrupted" if state == "interrupted" else ""
        _fulfill(route, status=200, content_type="application/json", body=json.dumps({"state": state, "message": message}))

    page.route("**/api/backups/download/*/status", asked_again)
    row.locator("button").nth(1).click()
    f.wait_for_selector("#dlg .bk-pw")
    f.locator("#dlg .bk-sure input").check()
    f.locator("#dlg-btns button", has_text="Download").click()
    waits = wait_until(lambda: dialog(f) and len(android) >= 4, 10)  # a call of Playwright lets the route answer
    check(f"{case}: download – interrupted, waits for another request", waits and f.locator("#dlg-body .msg-error").count() == 0
          and f.locator("#dlg-body .progress .spinner").count() == 1, dialog(f)["body"][:120])
    done = wait_until(lambda: "in a moment" in dialog(f)["body"], 10)
    check(f"{case}: download – asked for again, then the success text", done and f.locator("#dlg-body .msg-success").count() == 1
          and f.locator("#dlg-body .msg-error").count() == 0, dialog(f)["body"][:160])
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: f.locator("#dlg[open]").count() == 0)
    page.unroute("**/api/backups/download/*/status")
    _native_download_failed(c, row)
    f.evaluate("() => { HTMLAnchorElement.prototype.click = window.__click; }")


def _native_download_failed(c, row):
    """Download of a device backup (answers played, called with the link kept from starting): followed in its dialog like
    an app backup – "Your browser downloads the file …", then the broken transfer as an error there."""
    case, f, page = c.case, c.f, c.page
    answers = []

    def status(route):
        """Once "sending", then the transfer broken off."""
        answers.append(route.request.url)
        _fulfill(route, json={"state": "sending", "message": ""} if len(answers) == 1 else {"state": "failed", "message": "Transfer interrupted"})

    page.route("**/api/backups/*/download", lambda r: _fulfill(r, json={
        "kind": "native", "token": "demo", "filename": "hall.zip", "size": 4096, "expires_in": 600}))
    page.route("**/api/backups/download/*/status", status)
    row.locator("button").nth(1).click()
    f.wait_for_selector("#dlg .bk-sure")
    no_password = f.locator("#dlg .bk-pw").count() == 0
    f.locator("#dlg .bk-sure input").check()
    f.locator("#dlg-btns button", has_text="Download").click()
    sending = wait_until(lambda: "Your browser downloads the file …" in dialog(f)["body"])
    shown = wait_until(lambda: "Transfer interrupted" in dialog(f)["body"], 10)
    check(f"{case}: download of a device backup – followed, broken transfer as an error in the dialog", no_password and sending and shown
          and f.locator("#dlg-body .msg-error").count() == 1 and dialog(f)["buttons"] == [["Close", False]], dialog(f)["body"][:160])
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: f.locator("#dlg[open]").count() == 0)
    page.unroute("**/api/backups/download/*/status")
    page.unroute("**/api/backups/*/download")


def _late_answers(c):
    """Answers that arrive after their dialog step was left (requests held here, then passed on to the demo): the
    restore preview after Escape opens nothing, a prepared download does not replace another dialog, and the X in the
    restore of the "Backups" dialog of a device leads back to its list although the preview answers first."""
    case, f, page = c.case, c.f, c.page
    held = {}

    def hold(name):
        """Handler that keeps a request until release(name)."""
        return lambda route: held.__setitem__(name, route)

    def waiting(name):
        """Wait until the request is held (the call of the page lets the handler run)."""
        return wait_until(lambda: f.evaluate("() => true") and name in held)

    def release(name):
        """Pass the held request on and wait until the page has worked on its answer (a request of its own after it)."""
        route = held.pop(name, None)
        if route is None:
            return
        url = route.request.url
        with page.expect_response(lambda r: r.url == url) as answer:
            try:
                route.continue_()
            except PlaywrightError:   # the page gave the request up meanwhile
                pass
        answer.value.finished()
        f.evaluate("() => fetch('api/state', {cache: 'no-store'}).then(r => r.text()).then(() => true)")

    page.route("**/api/backups/*/preview", hold("preview"))
    page.route("**/api/backups/*/download", hold("download"))
    _open_tab(c)
    first = f.locator("#bk-cards .bk-row:not(.bk-head)").first
    first.locator(".bk-tog").click()
    row = f.locator("#bk-cards .bk-list .bk-item:not(.bk-head)").first
    row.locator("button", has_text="Restore").click()
    asked = waiting("preview")
    page.keyboard.press("Escape")
    left = wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    release("preview")
    check(f"{case}: late restore preview after Escape opens nothing", asked and left and not f.evaluate(DIALOG_OPEN_JS), dialog(f)["title"])
    row.locator("button").nth(1).click()
    asked = waiting("download")
    f.locator("#bk-now").click()
    wait_until(lambda: dialog(f)["title"] == "Back up now")
    release("download")
    check(f"{case}: late download does not replace another dialog", asked and f.evaluate(DIALOG_OPEN_JS)
          and dialog(f)["title"] == "Back up now", dialog(f)["title"])
    f.locator("#dlg-x").click()
    first.locator(".bk-tog").click()
    f.locator("#tab-devices").click()
    refresh_state(page, f)   # the table is drawn again before its menu is opened
    menu_items(f, "Kitchen light")
    f.locator("#rowmenu button", has_text="Backups").click()
    f.wait_for_selector("#dlg .bk-list")
    f.locator("#dlg .bk-item button", has_text="Restore").first.click()
    asked = waiting("preview")
    page.route("**/api/backups", hold("list"))
    f.locator("#dlg-x").click()
    asked = waiting("list") and asked
    release("preview")
    release("list")
    check(f"{case}: X in a restore leads back to the list of the device, the late preview is dropped", asked
          and wait_until(lambda: f.evaluate(DIALOG_OPEN_JS) and f.locator("#dlg .bk-list").count() == 1)
          and dialog(f)["title"] == "Backups", dialog(f)["title"])
    f.locator("#dlg-x").click()
    for pattern in ("**/api/backups", "**/api/backups/*/preview", "**/api/backups/*/download"):
        page.unroute(pattern)


def _native_run_requests(c):
    """The requests of a run of device backups (one device, all devices) carry confirm: the devices restart (state and
    answers played, nothing runs)."""
    case, f, page = c.case, c.f, c.page
    fake, posted = {"backup_job": None}, []

    def run(route):
        posted.append(route.request.post_data_json)
        fake["backup_job"] = {**RUN_JOB, "finished": False, "done": 0, "results": []}
        _fulfill(route, json={"started": True, "total": 1})

    def listed(route):
        """The backups with devices that can make a device backup."""
        try:
            answer = route.fetch().json()
        except PlaywrightError:
            return   # page closed or the request given up
        for d in answer["devices"]:
            d["native"] = True
        _fulfill(route, json=answer)

    def start():
        """Choose the device backup and start it; returns the body of the request."""
        f.locator("#dlg input[value=native]").check()
        f.locator("#dlg-btns button").last.click()
        wait_until(lambda: "Kitchen light: device backup" in dialog(f)["body"] and posted)
        f.locator("#dlg-btns button", has_text="Close").click()
        wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
        fake["backup_job"] = None
        refresh_state(page, f)
        return posted.pop() if posted else {}

    _fake_state(page, fake)
    page.route("**/api/backups", listed)
    page.route("**/api/backups/run", run)
    f.locator("#tab-devices").click()
    refresh_state(page, f)   # the table is drawn again before its menu is opened
    menu_items(f, "Kitchen light")
    f.locator("#rowmenu button", has_text="Backups").click()
    f.wait_for_selector("#dlg .bk-list")
    f.locator("#dlg-btns button", has_text="Back up now").click()
    f.wait_for_selector("#dlg .modes")
    one = start()
    check(f"{case}: device backup of one device – the request carries confirm",
          one == {"devices": [KITCHEN], "type": "native", "confirm": True}, str(one))
    _open_tab(c)
    f.locator("#bk-now").click()
    f.wait_for_selector("#dlg .modes")
    several = start()
    check(f"{case}: device backup of all devices – the request carries confirm",
          several == {"devices": "all", "type": "native", "confirm": True}, str(several))
    for pattern in ("**/api/backups/run", "**/api/backups", "**/api/state"):
        page.unroute(pattern)
    refresh_state(page, f)


def _download_import(c):
    """Download broken off while it is sent (_download_interrupted), download with the password
    shown once, import of the same file (stored already),
    delete, import again (marked Imported and Kept), a wrong password leads back."""
    case, f, page = c.case, c.f, c.page
    _open_tab(c)
    device = f.locator("#bk-cards .bk-row:not(.bk-head)", has_text="Hall").first
    device.locator(".bk-tog").click()
    row = f.locator("#bk-cards .bk-list .bk-item").nth(1)
    _download_interrupted(c, row)
    row.locator("button").nth(1).click()
    f.wait_for_selector("#dlg .bk-pw")
    d = dialog(f)
    password = f.locator("#dlg .bk-pw").input_value()
    check(f"{case}: download – password shown, Download after the tick", d["title"] == "Download backup" and len(password) >= 20
          and d["buttons"] == [["Cancel", False], ["Download", True]] and ".sfmb" in d["body"], f"{d['buttons']} {len(password)}")
    page.screenshot(path=c.out / f"{case}-backup-download.png")
    f.locator("#dlg .bk-sure input").check()
    with page.expect_download() as download:
        f.locator("#dlg-btns button", has_text="Download").click()
    path = c.out / f"{case}-backup.sfmb"
    download.value.save_as(path)
    blob = path.read_bytes()
    check(f"{case}: download – sealed file", len(blob) > 200 and b"ssid" not in blob and b"Hall" not in blob, str(len(blob)))
    sent = wait_until(lambda: f.locator("#dlg-body .msg-success").count() == 1)
    check(f"{case}: download – success once the server has sent the file", sent and f.locator("#dlg-body .msg-success").count() == 1
          and dialog(f)["buttons"] == [["Close", False]], dialog(f)["body"][:160])
    f.locator("#dlg-btns button", has_text="Close").click()

    def import_file(secret):
        if not f.locator("#dlg[open]").count():  # from the "Backups" dialog of the device
            f.locator("#tab-devices").click()
            menu_items(f, "Hall")
            f.locator("#rowmenu button", has_text="Backups").click()
            f.wait_for_selector("#dlg-btns button")
        f.locator("#dlg-btns button", has_text="Import backup").click()
        f.wait_for_selector("#dlg input[type=file]")
        check_button = f.locator("#dlg-btns button", has_text="Check file")
        blocked = check_button.is_disabled()
        f.locator("#dlg input[type=file]").set_input_files(str(path))
        f.locator("#dlg .bk-form input[type=text]").fill(secret)
        check_button.click()
        wait_until(lambda: f.locator("#dlg .prechk, #dlg-body .msg, #dlg-body p.bad:not([hidden])").count() > 0, timeout=15)
        return blocked

    blocked = import_file(password)
    d = dialog(f)
    check(f"{case}: import – Check file needs file and password", blocked)
    check(f"{case}: import – a stored backup is not imported twice", "cannot be imported" in d["body"] and "Already stored" in d["body"]
          and d["buttons"] == [["Close", False]], d["body"][:200])
    f.locator("#dlg-btns button", has_text="Close").click()
    f.wait_for_selector("#dlg .bk-list, #dlg .warnbox")
    f.locator("#dlg .bk-item button").last.click()
    wait_until(lambda: dialog(f)["title"] == "Delete backup?")
    f.locator("#dlg-btns button", has_text="Delete").click()
    wait_until(lambda: dialog(f)["title"] == "Backups" and "No backup" in dialog(f)["body"])
    check(f"{case}: delete – the device has no backup left", "No backup" in dialog(f)["body"], dialog(f)["body"][:120])
    import_file("wrong-password")
    d = dialog(f)
    kept = f.evaluate("""() => { const file = document.querySelector('#dlg input[type=file]'), pw = document.querySelector('#dlg .bk-form input[type=text]');
      return !!file && file.files.length === 1 && !!pw && pw.value === 'wrong-password'; }""")
    check(f"{case}: import – wrong password refused, the error stays in the step with file and password",
          "Wrong password" in d["body"] and kept and d["buttons"] == [["Cancel", False], ["Check file", False]], d["body"][:120])
    page.keyboard.press("Escape")   # Escape does what "Cancel" does: back to the device's backups
    check(f"{case}: import – Escape returns to the device's backups", wait_until(
        lambda: f.locator("#dlg[open] #dlg-btns button:text-is('Import backup')").count() == 1), dialog(f)["title"])
    import_file(password)
    d = dialog(f)
    check(f"{case}: import – check list and Import backup", "can be imported" in d["body"] and "Seal intact" in d["body"]
          and "Same device" in d["body"] and "Not stored yet" in d["body"] and d["buttons"][-1] == ["Import backup", False], d["body"][:300])
    check(f"{case}: import – “Not stored yet” is a green line",
          f.locator("#dlg .prechk > li.ok", has_text="Not stored yet").count() == 1)
    page.screenshot(path=c.out / f"{case}-backup-import.png")
    f.locator("#dlg-btns button", has_text="Import backup").click()
    f.wait_for_selector("#dlg .bk-list")
    text = f.locator("#dlg .bk-item").first.inner_text()
    check(f"{case}: import – marked Imported and Kept", "Imported" in text and "Kept" in text, text[:120])
    f.locator("#dlg-btns button", has_text="Close").click()


def _import_zip(c):
    """Import of a device backup (ZIP file of a Shelly) for Hall: the password field is hidden
    while a .zip file is chosen and "Check file" needs the file only; a ZIP of another model is
    refused with a red line and only "Close"; one of Hall's model shows the check list, the
    warning, the reason "Uploaded" and a key field while keys are stored, and is listed as
    "Uploaded" and "Kept" (no tag "Imported")."""
    case, f, page = c.case, c.f, c.page
    root = Path(__file__).resolve().parents[2]  # the ZIP file is built like the tests build it (app modules on the path)
    sys.path[:0] = [str(root / "tests"), str(root / "shelly_firmware_manager" / "app")]
    from fake_shelly import NATIVE_MANIFEST, native_zip

    hall = f.evaluate("async () => (await (await fetch('api/state')).json()).devices.find(d => d.name === 'Hall')")
    own = {**NATIVE_MANIFEST, "model": hall["model"], "app_name": hall["type"], "fw_ver": "1.7.5", "encrypt": True}
    other = c.out / f"{case}-other-backup.zip"
    other.write_bytes(native_zip(manifest={**own, "model": "SNSW-102P16EU", "app_name": "Plus1PM"}))
    good = c.out / f"{case}-device-backup.zip"
    good.write_bytes(native_zip(manifest=own))

    def choose(path):
        if not f.locator("#dlg[open]").count():
            f.locator("#tab-devices").click()
            try:
                menu_items(f, "Hall")
            except PlaywrightError:  # the table was drawn again (new state after the import before): once more
                page.wait_for_timeout(500)
                menu_items(f, "Hall")
            f.locator("#rowmenu button", has_text="Backups").click()
            f.wait_for_selector("#dlg-btns button")
        f.locator("#dlg-btns button", has_text="Import backup").click()
        f.wait_for_selector("#dlg input[type=file]")
        f.locator("#dlg input[type=file]").set_input_files(str(path))

    choose(other)
    hidden = f.locator("#dlg .bk-form input[type=text]").is_hidden()
    check(f"{case}: import ZIP – password field hidden, Check file with the file only",
          hidden and dialog(f)["buttons"] == [["Cancel", False], ["Check file", False]], str(dialog(f)["buttons"]))
    page.screenshot(path=c.out / f"{case}-backup-import-zip-chosen.png")
    f.locator("#dlg-btns button", has_text="Check file").click()
    wait_until(lambda: f.locator("#dlg .prechk").count() > 0, timeout=15)
    d = dialog(f)
    check(f"{case}: import ZIP – another model is refused", "cannot be imported" in d["body"]
          and f.locator("#dlg .prechk > li.err", has_text="Other model").count() == 1 and "SNSW-102P16EU (Plus1PM)" in d["body"]
          and d["buttons"] == [["Close", False]], d["body"][:300])
    f.locator("#dlg-btns button", has_text="Close").click()
    f.wait_for_selector("#dlg-btns button")
    choose(good)
    f.locator("#dlg-btns button", has_text="Check file").click()
    wait_until(lambda: f.locator("#dlg .prechk").count() > 0, timeout=15)
    d = dialog(f)
    lines = [f.locator("#dlg .prechk > li.ok", has_text=x).count() for x in ("Device backup (encrypted)", "Same model", "Not stored yet")]
    check(f"{case}: import ZIP – check list, warning and Import backup", "can be imported" in d["body"] and lines == [1, 1, 1]
          and "· Uploaded" in d["body"] and "Complete device backup" in d["body"] and f.locator("#dlg .warnbox").count() == 1
          and d["buttons"][-1] == ["Import backup", False], d["body"][:300])
    keys = f.evaluate("async () => (await (await fetch('api/state')).json()).backup_keys_store === true")
    check(f"{case}: import ZIP – key field only while keys are stored",
          (f.locator("#dlg input[aria-label='Key of the device backup']").count() == 1) == keys, str(keys))
    page.screenshot(path=c.out / f"{case}-backup-import-zip.png")
    f.locator("#dlg-btns button", has_text="Import backup").click()
    f.wait_for_selector("#dlg .bk-list")
    text = f.locator("#dlg .bk-item", has_text="Uploaded").first.inner_text()
    check(f"{case}: import ZIP – listed as Uploaded and Kept, without the tag Imported", "Imported" not in text and "Kept" in text, text[:160])
    f.locator("#dlg-btns button", has_text="Close").click()


def _back_up_now_blocked(c):
    """"Back up now" and "Set default config" of the tab (state faked): "Set default config"
    only while default configurations are managed; both greyed out with the reason during a
    schedule run; while a backup run goes on, or its result was not looked at yet, both stay
    enabled and "Set default config" opens that run or its result."""
    case, f, page = c.case, c.f, c.page
    fake = {"default_config_manage": False}
    _fake_state(page, fake)
    _open_tab(c)
    refresh_state(page, f)
    config = f.locator("#bk-config")
    check(f"{case}: Set default config hidden while default configurations are not managed", config.is_hidden())
    fake["default_config_manage"] = True
    refresh_state(page, f)
    check(f"{case}: Set default config right of Back up now", config.is_visible() and config.is_enabled()
          and config.evaluate("b => (b.previousElementSibling || {}).id") == "bk-now" and config.inner_text().strip() == "Set default config",
          config.inner_text())
    fake.update(backup_blocker="schedule_running", schedule_running="Night")
    refresh_state(page, f)
    button = f.locator("#bk-now")
    tip = button.get_attribute("data-tip")
    check(f"{case}: Back up now greyed out with the reason", button.is_disabled() and tip == "Schedule “Night” is running", tip)
    check(f"{case}: Set default config greyed out with the same reason", config.is_disabled()
          and config.get_attribute("data-tip") == tip, str(config.get_attribute("data-tip")))
    fake.update(backup_blocker="backup_running", schedule_running=None,
                backup_job={"kind": "backup", "total": 3, "done": 1, "finished": False, "devices": [], "steps": {}, "results": []})
    page.route("**/api/backups/run/clear", lambda r: _fulfill(r, json={"ok": True}))
    refresh_state(page, f)
    check(f"{case}: Back up now stays enabled during a backup run", button.is_enabled() and not button.get_attribute("data-tip"))
    enabled = config.is_enabled() and not config.get_attribute("data-tip")
    config.click()
    opened = wait_until(lambda: "Backing up … 1 of 3 devices" in dialog(f)["body"], 8)
    check(f"{case}: Set default config opens a running backup run", enabled and opened and dialog(f)["title"] == "Back up now",
          f"{enabled} {dialog(f)['title']} {dialog(f)['body'][:120]}")
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    fake.update(backup_blocker=None, backup_job={"kind": "app", "total": 1, "done": 1, "finished": True, "devices": [], "steps": {},
                                                 "results": [{"device": "Hall", "result": "failed", "detail": "Device not reachable: timeout"}]})
    refresh_state(page, f)
    enabled = config.is_enabled()
    config.click()
    opened = wait_until(lambda: "0 of 1 device backed up." in dialog(f)["body"], 8)
    check(f"{case}: Set default config opens the result of a backup run not looked at yet", enabled and opened
          and "Not stored – Device not reachable: timeout." in dialog(f)["body"], f"{enabled} {dialog(f)['title']} {dialog(f)['body'][:160]}")
    fake["backup_job"] = None
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    page.unroute("**/api/backups/run/clear")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _back_up_now(c):
    """One device from the card "No Backup", then all Shellys: progress and the result per device."""
    case, f, page = c.case, c.f, c.page
    _open_tab(c)
    f.locator("#bk-cards .bk-none", has_text="Terrace").locator("button").click()
    # Firmware 1.4.0: the backup type is shown, the device backup greyed out with its reason
    f.wait_for_selector("#dlg .modes")
    d = dialog(f)
    check(f"{case}: Back up now – one device: device backup greyed out with the reason",
          f.locator("#dlg input[value=native]").is_disabled() and "firmware older than 2.2.0" in d["body"]
          and "This device gets an app backup" in d["body"], d["body"][:200])
    f.locator("#dlg-btns button", has_text="Back up").last.click()
    done = wait_until(lambda: "Backup of Terrace stored" in dialog(f)["body"], timeout=15)
    check(f"{case}: Back up now – one device", done, dialog(f)["body"][:160])
    f.locator("#dlg-btns button", has_text="Close").click()
    f.locator("#bk-now").click()
    f.wait_for_selector("#dlg .modes")
    d = dialog(f)
    check(f"{case}: Back up now – all Shellys chosen", d["buttons"][-1][0].startswith("Back up ") and "All Shellys (" in d["body"]
          and "Selected devices" in d["body"], f"{d['buttons']} {d['body'][:80]}")
    types = f.evaluate("() => [...document.querySelectorAll('#dlg input[name=bk-type]')].map(i => i.value)")
    check(f"{case}: Back up now – only the types app and device backup", types == ["app", "native"], str(types))
    devices = f.locator("#dlg input[type=radio][name=bk-dev]")   # section "Devices" (the "Backup type" radios come first)
    devices.nth(1).check()
    check(f"{case}: Back up now – nothing selected, nothing to start", f.locator("#dlg-btns button").last.is_disabled())
    devices.first.check()
    f.locator("#dlg-btns button").last.click()
    f.wait_for_selector("#dlg .bk-progress")
    done = wait_until(lambda: "devices backed up." in dialog(f)["body"], timeout=60)
    d = dialog(f)
    check(f"{case}: Back up now – result per device", done and "Stored · " in d["body"] and "Not stored – " in d["body"]
          and "battery device asleep" in d["body"], d["body"][:300])
    check(f"{case}: no overflow (backup result)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=c.out / f"{case}-backup-run.png")
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: f.locator(".notice.bk-job").count() == 0)
    check(f"{case}: Back up now – no bar left after the result was closed", f.locator(".notice.bk-job").count() == 0)


# A finished run of one device backup whose key is not stored (state faked, see _run_keys)
KITCHEN = f"{0:032x}"  # Kitchen light of the demo
RUN_JOB = {"finished": True, "kind": "native", "total": 1, "done": 1, "keys": 1, "keys_stored": False, "device": "Kitchen light",
           "fallbacks": {}, "steps": {}, "results": [{"device": "Kitchen light", "result": "stored", "kind": "native", "size": 4096}]}
RUN_KEY = "demo-key-0123456789"  # the key the faked run/keys answers with
NO_KEYS_WAITING = "No keys are waiting – they were already confirmed as saved, or the app was restarted"  # 409 of run/keys
# The end of the text of each outcome of a restored device backup (restoreResult)
OUTCOMES = {"confirmed": "device backup of {time} restored.",
            "unconfirmed": "sent, but no restart of the device was detected – check the device.",
            "not_sent": "not restored – the restore command did not reach the device."}
DIALOG_OPEN_JS = "() => document.getElementById('dlg').open"
# The values of the read-only key fields of the open dialog (not part of its text)
KEY_FIELDS_JS = "() => [...document.querySelectorAll('#dlg-body input')].map(i => i.value)"
DIALOG_EMPTY_JS = "() => !document.getElementById('dlg-body').childNodes.length && !document.getElementById('dlg-btns').childNodes.length"


def _fake_state(page, fake):
    """Answer /api/state with the demo's state plus the values of fake (changed by the caller).
    A request the page gave up meanwhile (a newer one replaced it) is left as it is."""

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        try:
            s = route.fetch(headers=headers).json()
        except PlaywrightError:
            return   # page closed or the request given up
        s.update(fake)
        _fulfill(route, json=s)

    page.route("**/api/state", state)


def _run_keys(c):
    """Keys of a run of device backups (state and answers faked): a failed fetch shows the red
    message with "Try again" and sends no run/clear; the keys dialog stays open after Escape
    pressed five times without the tick; the tick and Close send run/clear with keys_saved and
    the closed dialog keeps nothing of its content; no keys waiting (409) shows the message
    with "Close" only, which sends no run/clear."""
    case, f, page = c.case, c.f, c.page
    fake, fetched, cleared = {"backup_job": dict(RUN_JOB), "restore": None}, [], []

    def keys(route):
        fetched.append(1)
        if len(fetched) == 1:
            _fulfill(route, status=503, body="Connection to the app lost")
        else:
            _fulfill(route, json={"keys": [{"id": KITCHEN, "device": "Kitchen light", "key": RUN_KEY}]},
                          headers={"Cache-Control": "no-store"})

    def clear(route):
        cleared.append(route.request.post_data_json)
        fake["backup_job"] = None
        _fulfill(route, json={"ok": True})

    _fake_state(page, fake)
    page.route("**/api/backups/run/keys", keys)
    page.route("**/api/backups/run/clear", clear)
    _open_tab(c)
    refresh_state(page, f)
    f.locator(".notice.bk-job", has_text="the keys of the device backups are not saved yet").locator("button").click()
    wait_until(lambda: "could not be fetched" in dialog(f)["body"])
    d = dialog(f)
    check(f"{case}: keys – failed fetch: red message, Close and Try again",
          "The keys of the device backups could not be fetched: Connection to the app lost" in d["body"]
          and f.locator("#dlg-body .msg-error").count() == 1 and [b[0] for b in d["buttons"]] == ["Close", "Try again"],
          f"{d['buttons']} {d['body'][:200]}")
    check(f"{case}: keys – no run/clear after the failed fetch", not cleared, str(cleared))
    f.locator("#dlg-btns button", has_text="Try again").click()
    shown = wait_until(lambda: RUN_KEY in f.evaluate(KEY_FIELDS_JS))
    check(f"{case}: keys – shown after Try again", shown, dialog(f)["body"][:200])
    for _ in range(5):
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)
    check(f"{case}: keys – dialog open after Escape pressed five times without the tick",
          f.evaluate(DIALOG_OPEN_JS) and RUN_KEY in f.evaluate(KEY_FIELDS_JS) and not cleared, str(cleared))
    f.locator("#dlg .bk-sure input").check()
    f.locator("#dlg-btns button", has_text="Close").click()
    closed = wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    check(f"{case}: keys – the tick and Close send run/clear with keys_saved", closed and cleared == [{"keys_saved": True}],
          str(cleared))
    check(f"{case}: keys – the closed dialog is emptied", wait_until(lambda: f.evaluate(DIALOG_EMPTY_JS)))
    # No keys waiting any more (confirmed in another tab, or the app restarted): nothing to try again;
    # first the reload after the close is answered (the bar of the run is gone)
    bar = f.locator(".notice.bk-job", has_text="the keys of the device backups are not saved yet")
    check(f"{case}: keys – the bar of the run is gone after the close", wait_until(lambda: not bar.count()))
    page.unroute("**/api/backups/run/keys")
    page.route("**/api/backups/run/keys", lambda route: _fulfill(route, status=409, body=NO_KEYS_WAITING))
    fake["backup_job"], cleared[:] = dict(RUN_JOB), []
    refresh_state(page, f)
    bar.locator("button").click()
    wait_until(lambda: NO_KEYS_WAITING in dialog(f)["body"])
    d = dialog(f)
    check(f"{case}: keys – none waiting (409): the message and Close only, no Try again",
          NO_KEYS_WAITING in d["body"] and "try again" not in d["body"].lower() and [b[0] for b in d["buttons"]] == ["Close"],
          f"{d['buttons']} {d['body'][:200]}")
    f.locator("#dlg-btns button", has_text="Close").click()
    closed = wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    check(f"{case}: keys – none waiting: Close sends no run/clear", closed and not cleared, str(cleared))
    page.unroute("**/api/backups/run/keys")
    page.unroute("**/api/backups/run/clear")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _restore_outcomes(c):
    """Result of a restored device backup (state faked): its own text per outcome – restart
    seen, sent without a restart seen, command not sent."""
    case, f, page = c.case, c.f, c.page
    fake = {"backup_job": None}

    def clear(route):
        fake["restore"] = None
        _fulfill(route, json={"ok": True})

    _fake_state(page, fake)
    page.route("**/api/backups/restore/clear", clear)
    _open_tab(c)
    ends = {outcome: text.split("{time} ")[-1] for outcome, text in OUTCOMES.items()}
    for outcome, end in ends.items():
        fake["restore"] = {"finished": True, "kind": "native", "name": "Kitchen light", "device": KITCHEN, "backup_at": 1_700_000_000,
                           "steps": [], "step": None, "error": None, "safety": None,
                           "result": {"native": True, "outcome": outcome, "confirmed": outcome == "confirmed",
                                      "same_device": True, "lost": None}}
        refresh_state(page, f)
        f.locator(".notice.bk-job", has_text="restoring the backup has finished").locator("button").click()
        shown = wait_until(lambda: "Kitchen light: device backup of" in dialog(f)["body"])
        body = dialog(f)["body"]
        others = [text for key, text in ends.items() if key != outcome]
        check(f"{case}: restore result – {outcome}", shown and end in body and not any(text in body for text in others), body[:240])
        f.locator("#dlg-btns button", has_text="Close").click()
        wait_until(lambda: not f.evaluate(DIALOG_OPEN_JS))
    page.unroute("**/api/backups/restore/clear")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _logs(c):
    """Logs tab: the red dot only for unread error entries, unread entries highlighted while
    the tab is open for the first time, filter "Backups"."""
    case, f, page = c.case, c.f, c.page
    f.locator("#tab-devices").click()
    refresh_state(page, f)
    mark = f.locator("#tab-logs .tab-unread")
    # The run of "Back up now" before reached not every device that should answer: an error
    check(f"{case}: Logs – mark for the backup run with a device not stored", mark.is_visible())

    def state(error):
        def answer(route):
            headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
            s = route.fetch(headers=headers).json()
            s["log_latest_error"] = s["log_latest"] if error else None
            _fulfill(route, json=s)
        return answer

    page.route("**/api/state", state(False))
    refresh_state(page, f)
    check(f"{case}: Logs – no mark for warnings and successes", mark.is_hidden())
    page.unroute("**/api/state")
    page.route("**/api/state", state(True))
    refresh_state(page, f)
    check(f"{case}: Logs – mark for an unread error entry", mark.is_visible())
    # Red dot over the icon: the tab keeps its width with and without the mark
    widths = f.evaluate("""() => { const tab = document.getElementById('tab-logs'), m = tab.querySelector('.tab-unread');
      const w = () => tab.getBoundingClientRect().width, on = w(); m.hidden = true; const off = w(); m.hidden = false;
      return [on, off, getComputedStyle(m).position]; }""")
    check(f"{case}: Logs – the dot lies over the icon, tab width unchanged",
          abs(widths[0] - widths[1]) < 0.5 and widths[2] == "absolute", str(widths))
    red = f.evaluate("""() => { const probe = document.createElement('div'); probe.style.background = 'var(--error-color)';
      document.body.append(probe); const want = getComputedStyle(probe).backgroundColor; probe.remove();
      return getComputedStyle(document.querySelector('#tab-logs .tab-unread')).backgroundColor === want; }""")
    check(f"{case}: Logs – the mark is red", red)
    page.screenshot(path=c.out / f"{case}-logs-mark.png")
    page.unroute("**/api/state")
    f.locator("#tab-logs").click()
    f.wait_for_selector("#log-list .log, #log-list .log-m")
    unread = f.locator("#log-list .unread")
    wait_until(lambda: unread.count() > 0)
    total = f.locator("#log-list .log, #log-list .log-m").count()
    check(f"{case}: Logs – unread entries highlighted, older ones not", 0 < unread.count() < total, f"{unread.count()} of {total}")
    check(f"{case}: Logs – mark gone in the tab", mark.is_hidden())
    page.screenshot(path=c.out / f"{case}-logs-unread.png")
    kinds = f.evaluate("() => [...document.querySelectorAll('#view-logs .filter-item')].map(b => b.firstChild.textContent)")
    check(f"{case}: Logs – filter Backups", "Backups" in kinds, str(kinds))
    # "Back up now" for all Shellys (run before): one entry for the run, its devices below it
    entries = f.locator("#log-list .log, #log-list .log-m")
    run = entries.filter(has_text="Backup run").first
    line = run.locator("summary").first.inner_text()
    found = re.search(r"Backup run · manual · (\d+) devices · \d+ s · \d+ stored", line)
    devices = run.locator("li").count()
    check(f"{case}: Logs – one entry for a run of “Back up now”, one line per device", bool(found) and devices == int(found[1]),
          f"{line} / {devices}")
    # Schedule run "Backup": the device lines coloured like "Back up now", the left-out one neutral
    sched = entries.filter(has_text="“Weekly backup”: Backup").first
    lines = sched.evaluate("""e => [...e.querySelectorAll('li')].map(li => li.textContent.split(':')[0] + '=' + li.className)""")
    check(f"{case}: Logs – schedule Backup lines coloured like “Back up now”", lines == [
        "Kitchen light=okc", "Bathroom=okc", "Doorbell=warnc", "Hall=bad", "Garage door=neutral"], str(lines))
    texts = sched.evaluate("e => e.textContent")
    check(f"{case}: Logs – unchanged explained", "Bathroom: unchanged – same as the last backup" in texts, texts[:300])
    single = entries.filter(has_text="backup stored · manual").count()
    check(f"{case}: Logs – no entry per device of the run", single <= 2, str(single))
    f.locator("#tab-devices").click()
    f.locator("#tab-logs").click()
    f.wait_for_selector("#log-list .log, #log-list .log-m")
    wait_until(lambda: unread.count() == 0)
    check(f"{case}: Logs – nothing highlighted at the next visit", unread.count() == 0)


def _other_tabs(c):
    """Schedules: the action "Backup" with its result; Settings: card "Backups"."""
    case, f = c.case, c.f
    f.locator("#tab-schedules").click()
    card = f.locator("#view-schedules .sch-row, #view-schedules tr", has_text="Weekly backup").first
    card.wait_for()
    text = card.inner_text()
    check(f"{case}: schedule Backup – stored, unchanged, asleep, not backed up",
          "3 stored · 17 unchanged · 1 asleep · 2 not backed up · 2 left out" in text, text[:200])
    parts = f.evaluate("""() => [...document.querySelectorAll('#view-schedules .sch-last .sub .nowrap')].map(s => s.textContent)""")
    check(f"{case}: schedule Backup – the result wraps only between its parts", "1 asleep" in parts and "2 left out" in parts, str(parts))
    if c.width <= 700:
        check(f"{case}: phone tiles of the schedules without line, own surface", f.evaluate(TILE_JS, "#view-schedules .sch-row:not(.sch-head)"))
    f.locator("#tab-settings").click()
    f.wait_for_selector("#view-settings .card")
    card = f.locator("#view-settings .card", has=f.locator(".card-head h2", has_text="Backups")).first
    text = card.inner_text()
    check(f"{case}: settings – card Backups with both options and the storage note", "Back up before every installation" in text
          and "Keep backups per device" in text and "encrypted" in text, text[:300])
    check(f"{case}: no overflow (settings)", f.evaluate(OVERFLOW_JS) <= 0)


def _keyboard(c):
    """Keyboard: the focus survives a redraw, the row menu and a dialog give it back, a
    dialog is named by its title and keeps the focus inside at a new step, the space bar
    sorts, the tabs name the chosen one."""
    case, f, page = c.case, c.f, c.page
    f.locator("#tab-devices").click()
    f.wait_for_selector("#dev-cards table")
    tabs = f.evaluate("() => [...document.querySelectorAll('[role=tab]')].map(t => [t.getAttribute('aria-selected'), t.getAttribute('aria-controls')])")
    check(f"{case}: keyboard – tabs name the chosen one and their views",
          tabs == [[str(tab == "devices").lower(), f"view-{tab}"] for tab in TABS], str(tabs))
    button = f.locator("#dev-cards td.c-menu button[aria-label='Actions for Kitchen light']")
    button.focus()
    own = f.evaluate(ACTIVE_JS)
    f.evaluate("() => document.getElementById('dev-search').dispatchEvent(new Event('input'))")  # redraws the list
    check(f"{case}: keyboard – focus stays on its control when the list is redrawn", f.evaluate(ACTIVE_JS) == own
          and f.evaluate("() => document.activeElement.isConnected"), f.evaluate(ACTIVE_JS))
    page.keyboard.press("Enter")
    f.wait_for_selector("#rowmenu:not([hidden])")
    inside = f.evaluate("() => document.getElementById('rowmenu').contains(document.activeElement)")
    page.keyboard.press("Escape")
    check(f"{case}: keyboard – Escape closes the row menu and returns the focus", inside and f.locator("#rowmenu").is_hidden()
          and f.evaluate(ACTIVE_JS) == own, f.evaluate(ACTIVE_JS))
    page.keyboard.press("Enter")
    f.locator("#rowmenu button", has_text="Device password").click()
    f.wait_for_selector("#dlg[open]")
    named = f.evaluate("() => document.getElementById(document.getElementById('dlg').getAttribute('aria-labelledby')).textContent")
    check(f"{case}: keyboard – dialog named by its title, focus on its first control", "Device password" in named
          and f.evaluate("() => document.activeElement.id") == "dlg-x", named)
    f.locator("#dlg-btns button").last.click()  # next step without a password: the error stays in the step
    f.wait_for_selector("#dlg [role=alert]:visible")
    check(f"{case}: keyboard – an input error keeps the focus in the dialog and is announced",
          f.evaluate("() => document.getElementById('dlg').contains(document.activeElement)")
          and "No password entered." in f.locator("#dlg [role=alert]").inner_text(), f.evaluate(ACTIVE_JS))
    page.keyboard.press("Escape")
    wait_until(lambda: f.evaluate(ACTIVE_JS) == own)
    check(f"{case}: keyboard – closing the dialog returns the focus", f.evaluate(ACTIVE_JS) == own, f.evaluate(ACTIVE_JS))
    head = f.locator("#dev-cards th.c-device").first
    head.focus()
    page.keyboard.press("Space")
    order = f.evaluate("() => { const a = document.activeElement; return [a.tagName, a.getAttribute('aria-sort')]; }")
    page.keyboard.press("Space")
    again = f.evaluate("() => { const a = document.activeElement; return [a.tagName, a.getAttribute('aria-sort')]; }")
    check(f"{case}: keyboard – the space bar sorts, the head keeps the focus and names the order",
          order == ["TH", "descending"] and again == ["TH", "ascending"], f"{order} {again}")


def _contrast(c):
    """Coloured text is mixed towards the text colour: at least 4.5:1 for the active tab,
    links, a new version, error text and grey tags (the fallback colours of the app)."""
    case, f = c.case, c.f
    f.locator("#tab-devices").click()
    f.wait_for_selector("#dev-cards table")
    values = f.evaluate(CONTRAST_JS, [".tab.active", "#dev-cards td a", "#dev-cards .newver", "#dev-cards .tag:not([class*=' '])"])
    f.locator("#tab-logs").click()
    f.wait_for_selector("#log-list .log, #log-list .log-m")
    values += f.evaluate(CONTRAST_JS, ["#log-list .bad", "#log-list .tag.sev-warning"])
    check(f"{case}: contrast of coloured text at least 4.5:1", all(value is not None and value >= 4.5 for _sel, value in values), str(values))


def _languages(browser, out, width, scheme, embedded):
    """Six tabs: every tab with its whole label, the active one in view (the strip scrolls
    sideways where the tabs do not fit), in English and German; German terms of the Backups tab; no overflow.
    Only the dictionary of the page language is loaded; a status message of the server is shown translated."""
    for lang in ("en", "de"):
        case = f"backups-{lang}-{width}-{scheme}{'-embedded' if embedded else ''}"
        script = f"localStorage.setItem({json.dumps(GERMAN)}, {json.dumps(json.dumps(lang))})"
        ctx, page, f, errors = open_page(browser, BACKUPS, width, scheme, embedded, init=script)
        f.wait_for_selector("#dev-cards tr", state="attached")
        scripts = f.evaluate("""() => performance.getEntriesByType('resource').map(e => new URL(e.name).pathname.split('/').pop())
          .filter(n => n.endsWith('.js'))""")
        check(f"{case}: only the dictionary of the language is loaded", scripts == ["start.js", *(["i18n-de.js"] if lang == "de" else []), "app.js"],
              str(scripts))
        if lang == "de" and width > 700:  # a status message of the server, translated
            f.locator("#dev-cards tr", has_text="Guest room").first.locator("td.c-status .pill").first.click()
            f.wait_for_selector("#dlg .dmsg")
            shown = f.locator("#dlg .dmsg").inner_text()
            check(f"{case}: status message of the server in German", shown == "Geräteadresse 203.0.113.7 liegt in keinem privaten Netz", shown)
            page.keyboard.press("Escape")
        for tab in TABS:
            f.locator(f"#tab-{tab}").click()
            page.wait_for_timeout(200)
            tabs = f.evaluate(TAB_STRIP_JS)
            check(f"{case}: six tabs, labels not cut, the active one in view, the strip scrolls where they do not fit ({tab})",
                  tabs_fit(tabs, width), str(tabs))
            check(f"{case}: no overflow ({tab})", f.evaluate(OVERFLOW_JS) <= 0)
        f.locator("#tab-backups").click()
        f.wait_for_selector("#bk-cards .card.backups")
        if lang == "de":
            text = f.locator("#view-backups").inner_text()
            check(f"{case}: German terms", all(term in text for term in ("Jetzt sichern", "Kein Backup", "Verschlüsselt gespeichert")
                                                 ) and f.locator("#tab-backups").inner_text().strip() == "Backups & Konfiguration", text[:200])
            f.locator("#bk-cards .bk-row:not(.bk-head)").first.locator(".bk-tog").click()
            f.locator("#bk-cards .bk-list .bk-item button").first.wait_for()
            text = f.locator("#bk-cards .bk-list").inner_text()
            check(f"{case}: German terms of a backup", "Wiederherstellen" in text and ("Anlass" in text or width <= 700), text[:200])
        check(f"{case}: no overflow (backups)", f.evaluate(OVERFLOW_JS) <= 0)
        check(f"{case}: columns of a device row do not run into each other", not f.evaluate(CELLS_OVERLAP_JS))
        page.screenshot(path=out / f"{case}-backups.png", full_page=not embedded)
        check(f"{case}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()


def backups(browser, out):
    """Quick: a phone (embedded) and a desktop viewport, the tabs also in German; --full
    adds 412 px embedded dark, 768 px light and 1440 px dark. The cases that change the
    demo state (restore, download and import, back up now) run once, on the desktop."""
    cases = (((360, "light", True), (412, "dark", True), (768, "light", False), (1440, "light", False), (1440, "dark", False))
             if FULL else ((360, "light", True), (1440, "light", False)))
    for number, (width, scheme, embedded) in enumerate(cases):
        case = f"backups-{width}-{scheme}{'-embedded' if embedded else ''}"
        # a file with a wrong password is refused on purpose (400), so is the first fetch of the keys of a run (503, _run_keys)
        ctx, page, f, errors = open_page(browser, BACKUPS, width, scheme, embedded,
                                         ignore=("/api/backups/import/check", "/api/backups/run/keys"))
        c = SimpleNamespace(case=case, f=f, page=page, out=out, width=width, embedded=embedded)
        _tab(c)
        _entry_points(c)
        _page_behind_dialog(c)
        _other_tabs(c)
        _back_up_now_blocked(c)
        _native_run_requests(c)
        _late_answers(c)
        if not embedded:
            _contrast(c)  # the colours of the app itself, not those of a theme
        if width > 700:
            _keyboard(c)
        if number == len(cases) - 1:
            _restore(c)
            _download_import(c)
            _import_zip(c)
            _back_up_now(c)
            _run_keys(c)
            _restore_outcomes(c)
            _logs(c)
        check(f"{case}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()
        _languages(browser, out, width, scheme, embedded)
