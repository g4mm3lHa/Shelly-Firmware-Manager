"""Feature suite store_transfer: firmware store and backup export/import, device passwords,
first start (demos "idle" 8801, "first" 8806, "backups" 8808)."""

import json
import time
import zipfile

from features.base import BACKUPS, FIRST, IDLE, OVERFLOW_JS, check, dialog, open_page, ui_frame, wait_until


def _export_import(c, page, f, out):
    """Export with the generated password, then import the downloaded file again. Returns
    the file and its password."""
    f.click("#store-export")
    f.wait_for_selector("#dlg-body .pw-row input")
    password = f.input_value("#dlg-body .pw-row input")
    d = dialog(f)
    check(f"{c}: export dialog", d["title"] == "Export firmware" and "Files" in d["body"], d["body"][:120])
    check(f"{c}: generated password, 5 groups", len(password) == 24 and password.count("-") == 4, password)
    check(f"{c}: copy button visible", f.locator('#dlg-body .pw-row button[aria-label="Copy password"]').is_visible())
    # Without the Clipboard API (no secure context, e.g. HA over plain HTTP) the password is
    # copied through a selected helper field inside the modal dialog (outside it is inert)
    f.evaluate("""() => { Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true});
      window.__copied = null; document.addEventListener('copy', () => { window.__copied = String(getSelection()); }, {once: true}); }""")
    f.locator('#dlg-body .pw-row button[aria-label="Copy password"]').click()
    copied = wait_until(lambda: f.evaluate("() => window.__copied") is not None) and f.evaluate("() => window.__copied")
    check(f"{c}: copy without Clipboard API", copied == password, str(copied))
    full = f.evaluate("() => { const i = document.querySelector('#dlg-body .pw-row input'); return i.scrollWidth <= i.clientWidth + 1; }")
    check(f"{c}: password not cut off", full)
    check(f"{c}: Export disabled before the acknowledgment", d["buttons"][-1] == ["Export", True], str(d["buttons"]))
    f.locator("#dlg-body label.check input").check()
    check(f"{c}: Export enabled after it", dialog(f)["buttons"][-1] == ["Export", False])
    page.screenshot(path=out / f"store-export-{c}.png")
    with page.expect_download() as info:
        f.locator("#dlg-btns button", has_text="Export").click()
    path = out / f"export-{c}.zip"
    info.value.save_as(path)
    check(f"{c}: export downloaded", zipfile.is_zipfile(path) and "manifest.json" in zipfile.ZipFile(path).namelist())
    check(f"{c}: success message", wait_until(lambda: "downloads it" in dialog(f)["body"]))
    f.click("#dlg-x")
    # Import: wrong password first, then the right one
    for pw, ok in (("AAAA-BBBB-CCCC-DDDD-EEEE", False), (password.lower(), True)):
        f.click("#store-import")
        f.wait_for_selector('#dlg-body input[type="file"]')
        f.set_input_files('#dlg-body input[type="file"]', str(path))
        f.fill("#dlg-body input.mono", pw)
        f.locator("#dlg-btns button", has_text="Check file").click()
        if not ok:
            check(f"{c}: wrong password refused", wait_until(lambda: "Wrong export password" in dialog(f)["body"]))
            f.click("#dlg-x")
            continue
        check(f"{c}: import checked", wait_until(lambda: "nothing was changed" in dialog(f)["body"]))
        d = dialog(f)
        check(f"{c}: counts (already stored)", "1 already stored" in d["body"].replace("\n", " "), d["body"][:300])
        check(f"{c}: finish button", d["buttons"][-1][0] == "Finish import", str(d["buttons"]))
        check(f"{c}: import disabled before the acknowledgment", d["buttons"][-1][1] is True, str(d["buttons"]))
        check(f"{c}: imported files marked", "stored as “Imported”" in d["body"], d["body"][:300])
        f.locator("#dlg-body label.check input").check()
        page.screenshot(path=out / f"store-import-{c}.png")
        f.locator("#dlg-btns button", has_text="Finish import").click()
        check(f"{c}: import done", wait_until(lambda: "0 new files stored" in dialog(f)["body"]), dialog(f)["body"][:200])
        f.click("#dlg-x")
    return path, password


def _export_failures(browser, out):
    """Export dialog, the download refused or never started (1440 px): an export replaced by the
    export of another tab is refused by the server (409, its status names the reason); a
    download the browser does not start (here: its link click does nothing) shows "Preparing
    the export …" with a spinner, then after 15 s that it was not started; status requests that
    fail on the way (network error, 502, a page that is not JSON) are asked again; a transfer broken
    off while it is sent shows "Your browser downloads the file …", then "Transfer interrupted" –
    at once once the link serves no further request, after 10 s without a new request while it does."""
    c = "export-failure-1440-light"
    # The refused download of the replaced export is the error under test (HTTP 409)
    ctx, page, f, errors = open_page(browser, IDLE, 1440, "light", False, ignore=("/api/firmware/export/",))
    f.click("#tab-settings")
    f.wait_for_selector("#store-export")

    def open_export():
        f.click("#store-export")
        f.wait_for_selector("#dlg-body .pw-row input")
        f.locator("#dlg-body label.check input").check()

    open_export()
    # Another tab prepares its own export: this dialog's token is replaced (no download yet)
    status = f.evaluate("""() => fetch('api/firmware/export', {method: 'POST', body: '{}', headers: {'Content-Type': 'application/json',
      'X-CSRF-Token': document.querySelector('meta[name=csrf]').content}}).then(r => r.status)""")
    check(f"{c}: second export prepared", status == 200, str(status))
    f.locator("#dlg-btns button", has_text="Export").click()
    shown = wait_until(lambda: "Export expired – please start it again" in dialog(f)["body"], 10)
    d = dialog(f)
    check(f"{c}: replaced export – reason in the dialog", shown and d["title"] == "Export firmware"
          and f.locator("#dlg-body .msg-error").count() == 1 and "downloads it" not in d["body"], d["body"][:160])
    page.screenshot(path=out / f"store-export-{c}-refused.png")
    f.click("#dlg-x")
    # The browser never asks for the file (as a webview that ignores download links): the click
    # on the download link does nothing, the status stays "waiting". A route of Playwright cannot
    # stand in here: Chromium fetches a download past it
    f.evaluate("""() => { const click = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { if (!this.download) click.call(this); }; }""")
    failures = []

    def flaky(route):
        """The first three status requests fail as a proxy or network can let them fail."""
        failures.append(route.request.url)
        if len(failures) == 1:
            route.abort()
        elif len(failures) <= 3:
            route.fulfill(status=502 if len(failures) == 2 else 200, content_type="text/html", body="<html>proxy</html>")
        else:
            route.continue_()

    page.route("**/api/firmware/export/*/status", flaky)
    open_export()
    f.locator("#dlg-btns button", has_text="Export").click()
    preparing = wait_until(lambda: "Preparing the export …" in dialog(f)["body"])
    check(f"{c}: preparing with a spinner", preparing and f.locator("#dlg-body .progress .spinner").count() == 1,
          dialog(f)["body"][:120])
    page.screenshot(path=out / f"store-export-{c}-preparing.png")
    shown = wait_until(lambda: "The browser did not start the download." in dialog(f)["body"], 25)
    check(f"{c}: download not started – after 15 s", shown and f.locator("#dlg-body .msg-error").count() == 1, dialog(f)["body"][:160])
    check(f"{c}: failed status requests asked again", len(failures) > 3, str(len(failures)))
    page.screenshot(path=out / f"store-export-{c}-not-started.png")
    f.click("#dlg-x")
    page.unroute("**/api/firmware/export/*/status")
    # A transfer broken off while it is sent (as a webview that reads only the head of the answer):
    # the status answers "sending", then "failed" – the demo cannot break a transfer off, so the
    # status route stands in (the link click still does nothing)
    answers = []

    def interrupted(route):
        """Three answers "sending", then the transfer broken off."""
        answers.append(route.request.url)
        state = {"state": "sending", "message": ""} if len(answers) <= 3 else {"state": "failed", "message": "Transfer interrupted"}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(state))

    page.route("**/api/firmware/export/*/status", interrupted)
    open_export()
    f.locator("#dlg-btns button", has_text="Export").click()
    sending = wait_until(lambda: "Your browser downloads the file …" in dialog(f)["body"])
    check(f"{c}: sending text with a spinner", sending and f.locator("#dlg-body .progress .spinner").count() == 1
          and "downloads it" not in dialog(f)["body"], dialog(f)["body"][:120])
    page.screenshot(path=out / f"store-export-{c}-sending.png")
    shown = wait_until(lambda: "Transfer interrupted" in dialog(f)["body"], 10)
    check(f"{c}: broken transfer – error in the dialog", shown and f.locator("#dlg-body .msg-error").count() == 1
          and "downloads it" not in dialog(f)["body"], dialog(f)["body"][:160])
    page.screenshot(path=out / f"store-export-{c}-interrupted.png")
    f.click("#dlg-x")
    page.unroute("**/api/firmware/export/*/status")
    # A request broken off while the link serves another one (the Home Assistant app on Android: the
    # download manager asks again): the status answers "interrupted"; with no new request the dialog
    # keeps waiting for 10 s, then shows "Transfer interrupted" (the status route stands in)
    seen = []

    def no_new_request(route):
        """Two answers "sending", then "interrupted" for good; notes when "interrupted" was answered first."""
        seen.append(time.monotonic())
        state = {"state": "sending", "message": ""} if len(seen) <= 2 else {"state": "interrupted", "message": "Transfer interrupted"}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(state))

    page.route("**/api/firmware/export/*/status", no_new_request)
    open_export()
    f.locator("#dlg-btns button", has_text="Export").click()
    waits = wait_until(lambda: dialog(f) and len(seen) >= 6, 15)  # a call of Playwright lets the route answer
    d = dialog(f)
    check(f"{c}: interrupted – the dialog waits for another request", waits and "Your browser downloads the file …" in d["body"]
          and f.locator("#dlg-body .msg-error").count() == 0 and f.locator("#dlg-body .progress .spinner").count() == 1, d["body"][:160])
    shown = wait_until(lambda: "Transfer interrupted" in dialog(f)["body"], 15)
    waited = time.monotonic() - seen[2]
    check(f"{c}: interrupted – error after 10 s without a new request", shown and f.locator("#dlg-body .msg-error").count() == 1
          and 9 <= waited <= 13, f"{waited:.1f} s {dialog(f)['body'][:120]}")
    f.click("#dlg-x")
    page.unroute("**/api/firmware/export/*/status")
    check(f"{c}: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


def _import_file(f, button, path, password):
    """Import step 1 of the button (#store-import, #backup-store-import) with file and
    password; waits for the summary or the refusal. Returns the dialog."""
    f.click(button)
    f.wait_for_selector('#dlg-body input[type="file"]')
    f.set_input_files('#dlg-body input[type="file"]', str(path))
    f.fill("#dlg-body input.mono", password)
    f.locator("#dlg-btns button", has_text="Check file").click()
    wait_until(lambda: "nothing was changed" in dialog(f)["body"] or f.locator("#dlg-body p.bad:not([hidden])").count() > 0, 30)
    return dialog(f)


def _backup_store(browser, out, store_file):
    """Card "Backups", block "Backup store" (demo "backups" 8808, without device backups):
    export with its own password, no stored-keys section; each import refuses the file of
    the other one; import of the same file (every backup stored already, "Finish import"
    after the tick)."""
    c = "backup-store-1440-light"
    # Files of the other kind are refused on purpose (HTTP 400)
    ctx, page, f, errors = open_page(browser, BACKUPS, 1440, "light", False, ignore=("import/check",))
    f.click("#tab-settings")
    f.wait_for_selector("#backup-store-export")
    order = f.evaluate("""() => [...document.querySelectorAll('#settings-form .form > *')]
      .map(e => e.classList.contains('set-store') ? e.id : (e.querySelector('input,select,textarea,.pins') || {}).id || '')
      .filter(x => ['opt-backup_keep', 'backup-store-block', 'opt-backup_keys_store'].includes(x))""")
    check(f"{c}: block in the card Backups after Keep backups per device",
          order == ["opt-backup_keep", "backup-store-block", "opt-backup_keys_store"], str(order))
    f.click("#backup-store-export")
    f.wait_for_selector("#dlg-body .pw-row input")
    password = f.input_value("#dlg-body .pw-row input")
    d = dialog(f)
    check(f"{c}: export dialog", d["title"] == "Export backups" and "backups of device settings" in d["body"]
          and "shelly-backups-" in d["body"], d["body"][:160])
    check(f"{c}: own generated password", len(password) == 24 and password.count("-") == 4, password)
    check(f"{c}: no stored keys without device backups", "Keys of the device backups" not in d["body"])
    check(f"{c}: Export disabled before the acknowledgment", d["buttons"][-1] == ["Export", True], str(d["buttons"]))
    f.locator("#dlg-body label.check input").check()
    page.screenshot(path=out / f"backup-export-{c}.png")
    with page.expect_download() as info:
        f.locator("#dlg-btns button", has_text="Export").click()
    path = out / f"backups-{c}.zip"
    info.value.save_as(path)
    names = zipfile.ZipFile(path).namelist() if zipfile.is_zipfile(path) else []
    check(f"{c}: backups only in the file", "manifest.json" in names and any(n.startswith("Backups/") for n in names)
          and not any(n.startswith(("Gen1/", "Gen2+/")) for n in names), str(names[:5]))
    check(f"{c}: success message", wait_until(lambda: "downloads it" in dialog(f)["body"]))
    f.click("#dlg-x")
    d = _import_file(f, "#backup-store-import", store_file[0], store_file[1])
    check(f"{c}: firmware store refused by the backup import", "firmware store only" in d["body"], d["body"][:200])
    f.click("#dlg-x")
    d = _import_file(f, "#store-import", path, password)
    check(f"{c}: backups refused by the store import", "backups only" in d["body"], d["body"][:200])
    f.click("#dlg-x")
    d = _import_file(f, "#backup-store-import", path, password.lower())
    check(f"{c}: import checked", d["title"] == "Import backups" and "nothing was changed" in d["body"], d["body"][:200])
    check(f"{c}: nothing new", " 0 new" in d["body"].replace("\n", " ") and d["buttons"][-1] == ["Finish import", True],
          str(d["buttons"]))
    check(f"{c}: marks named", "“Imported”" in d["body"] and "“Kept”" in d["body"], d["body"][:300])
    f.locator("#dlg-body label.check input").check()
    page.screenshot(path=out / f"backup-import-{c}.png")
    f.locator("#dlg-btns button", has_text="Finish import").click()
    check(f"{c}: import done", wait_until(lambda: "0 backups of device settings imported" in dialog(f)["body"]
                                          and "already stored" in dialog(f)["body"]), dialog(f)["body"][:200])
    f.click("#dlg-x")
    check(f"{c}: no overflow", f.evaluate(OVERFLOW_JS) <= 0)
    check(f"{c}: no console errors", not errors, "; ".join(errors[:3]))
    ctx.close()


def _import_in_parts(c, page, f, out):
    """A file above the 16 MiB Ingress limit is sent in parts of 8 MiB (here: a ZIP
    of 17 MiB without manifest – refused after the transfer, not by its size)."""
    path = out / "big-import.zip"
    if not path.exists():
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("data.bin", bytes(range(256)) * (17 * 4096))
    parts = []
    page.on("request", lambda r: parts.append(r.url) if r.url.endswith("/api/firmware/import") else None)
    f.click("#store-import")
    f.wait_for_selector('#dlg-body input[type="file"]')
    f.set_input_files('#dlg-body input[type="file"]', str(path))
    f.fill("#dlg-body input.mono", "AAAA-BBBB-CCCC-DDDD-EEEE")
    f.locator("#dlg-btns button", has_text="Check file").click()
    check(f"{c}: large file transferred, then checked",
          wait_until(lambda: "manifest.json missing" in dialog(f)["body"], 30), dialog(f)["body"][:120])
    check(f"{c}: sent in 3 parts", len(parts) == 3, str(len(parts)))
    f.click("#dlg-x")


def _bulk_passwords(c, page, f, out):
    """Dialog for several devices: steps per device, selection, confirmation."""
    f.click("#set-passwords")
    f.wait_for_selector("#dlg-body .bulk-list")
    d = dialog(f)
    rows = f.locator("#dlg-body .bulk-row").count()
    check(f"{c}: one row per device", rows == 25, str(rows))
    check(f"{c}: set is the default action", f.locator('#dlg-body input[value="set"]').is_checked())
    fits = f.locator("#dlg-body .bulk-row:not(.off)").count()
    check(f"{c}: count of fitting devices", f"All devices that fit ({fits} of 25)" in d["body"], d["body"][:200])
    unfit = f.evaluate("""() => { const det = document.querySelector('#dlg-body .bulk-off');
      return det && {last: det === det.parentElement.lastElementChild, open: det.open, rows: det.querySelectorAll('.bulk-row.off').length,
        title: det.querySelector('summary').textContent}; }""")
    check(f"{c}: devices that do not fit collapsed at the end", bool(unfit) and unfit["last"] and not unfit["open"]
          and unfit["rows"] == 25 - fits and unfit["title"] == f"{25 - fits} not possible", str(unfit))
    f.click("#dlg-body .bulk-off summary")
    check(f"{c}: protected without stored password greyed out", "store the current password first" in dialog(f)["body"])
    check(f"{c}: step per device", "→ enable protection" in d["body"])
    # Step 1 is "Continue" in blue; the red button with the count follows in the confirmation
    check(f"{c}: step 1 Continue in blue", d["buttons"][-1][0] == "Continue"
          and f.locator("#dlg-btns button").last.get_attribute("class") == "primary", str(d["buttons"]))
    f.locator("#dlg-body label.check", has_text="Store in this app").locator("input").uncheck()
    check(f"{c}: not stored: red box", f.locator("#dlg-body .warnbox.danger").count() == 1)
    page.screenshot(path=out / f"bulk-passwords-{c}.png", full_page=True)
    f.locator('#dlg-body input[value="store"]').check()
    d = dialog(f)
    stores = f.locator("#dlg-body .bulk-row:not(.off)").count()
    check(f"{c}: store mode: protected devices", "→ test and store" in d["body"] and stores > 0 and stores != fits, str(stores))
    check(f"{c}: store mode: no repeat field", not f.locator("#dlg-body label.field", has_text="Repeat password").is_visible())
    f.locator('#dlg-body input[value="set"]').check()
    f.locator("#dlg-btns button").last.click()
    check(f"{c}: password required", wait_until(lambda: "No password entered" in dialog(f)["body"]))
    f.click("#dlg-x")
    f.click("#set-passwords")
    f.wait_for_selector("#dlg-body .bulk-list")
    f.locator("#dlg-body .bulk-all input").uncheck()
    check(f"{c}: nothing selected: button disabled", dialog(f)["buttons"][-1][1] is True)
    f.locator("#dlg-body .bulk-all input").check()
    for field in f.locator('#dlg-body input[type="password"]').all():
        field.fill("Demo-Pass-1")
    f.locator("#dlg-btns button").last.click()
    check(f"{c}: second confirmation", wait_until(lambda: "I have stored the password securely" in dialog(f)["body"]))
    check(f"{c}: confirm disabled before the acknowledgment", dialog(f)["buttons"][-1][1] is True)
    check(f"{c}: red button with the count", dialog(f)["buttons"][-1][0] == f"Set on {fits} devices"
          and f.locator("#dlg-btns button").last.get_attribute("class") == "danger", str(dialog(f)["buttons"]))
    f.click("#dlg-x")


def _allow_downgrades_popup(c, page, f, out):
    """Ticking "Allow downgrades": popup with the red warning, "Enable" only after the
    acknowledgment; Cancel and Escape take the tick back (the demo has the option on)."""
    box = f.locator("#opt-allow_downgrade")
    box.uncheck()
    check(f"{c}: no popup when downgrades are switched off", not f.evaluate("() => document.getElementById('dlg').open"))
    box.check()
    d = dialog(f)
    check(f"{c}: popup when downgrades are switched on", d["title"] == "Allow downgrades?"
          and f.locator("#dlg-body .warnbox.danger").count() == 1 and "Applies only after saving." in d["body"], d["body"][:120])
    check(f"{c}: Enable disabled until the risk is acknowledged", d["buttons"] == [["Cancel", False], ["Enable", True]], str(d["buttons"]))
    page.screenshot(path=out / f"settings-downgrade-popup-{c}.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    check(f"{c}: Cancel takes the tick back", wait_until(lambda: not box.is_checked()))
    box.check()
    page.keyboard.press("Escape")
    check(f"{c}: Escape takes the tick back", wait_until(lambda: not box.is_checked()))
    box.check()
    f.locator("#dlg-body input[type=checkbox]").check()
    check(f"{c}: Enable is red and enabled after the acknowledgment", dialog(f)["buttons"] == [["Cancel", False], ["Enable", False]]
          and f.locator("#dlg-btns button").last.get_attribute("class") == "danger")
    f.locator("#dlg-btns button", has_text="Enable").click()
    check(f"{c}: Enable keeps the tick", wait_until(lambda: box.is_checked()
                                                    and not f.evaluate("() => document.getElementById('dlg').open")))


def store_transfer(browser, out):
    """Firmware store and backup export/import, device passwords for several devices, first start."""
    cases = ((360, "light", True), (1440, "dark", False))
    for width, scheme, embedded in cases:
        c = f"{width}-{scheme}{'-embedded' if embedded else ''}"
        # The wrong export password is refused on purpose (HTTP 400)
        ctx, page, f, errors = open_page(browser, IDLE, width, scheme, embedded, ignore=("import/check",))
        check(f"{c}: no first-start notice", f.locator("#notice").is_hidden())
        f.click("#tab-settings")
        f.wait_for_selector("#store-export")
        # Cards in independent column stacks (1440 px: two, phones: one); card n stands in
        # stack n mod columns, so reading the stacks row by row gives the card order
        stacks = f.evaluate("""() => [...document.querySelectorAll('#settings-form .set-stack')]
          .map(s => [...s.querySelectorAll('h2')].map(h => h.textContent))""")
        heads = [s[i] for i in range(max(map(len, stacks), default=0)) for s in stacks if i < len(s)]
        check(f"{c}: cards in the Settings tab", len(stacks) == (1 if width < 1168 else 2) and heads == [
            "Device Passwords", "Device Settings", "Checks", "Download Server", "Firmware & Storage", "Backups", "Home Assistant", "Logs",
            "Advanced", "Display"], str(stacks))
        order = f.evaluate("""() => [...document.querySelectorAll('#settings-form .form > *')]
          .map(e => e.classList.contains('set-store') ? e.id : (e.querySelector('input,select,textarea,.pins') || {}).id || '')
          .filter(x => ['opt-allow_downgrade', 'store-block', 'opt-import_max_mb'].includes(x))""")
        check(f"{c}: store block between Allow downgrades and Max. import size",
              order == ["opt-allow_downgrade", "store-block", "opt-import_max_mb"], str(order))
        check(f"{c}: import size option", f.locator("#opt-import_max_mb").input_value() == "100")
        _allow_downgrades_popup(c, page, f, out)
        page.screenshot(path=out / f"store-cards-{c}.png", full_page=True)
        store_file = _export_import(c, page, f, out)
        _import_in_parts(c, page, f, out)
        _bulk_passwords(c, page, f, out)
        check(f"{c}: no overflow", f.evaluate(OVERFLOW_JS) <= 0)
        check(f"{c}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()
    _backup_store(browser, out, store_file)
    _export_failures(browser, out)
    welcome = "Welcome – import a firmware store or backups?"
    for index, (width, scheme, embedded) in enumerate(cases):
        c = f"first-{width}-{scheme}{'-embedded' if embedded else ''}"
        ctx, page, f, errors = open_page(browser, FIRST, width, scheme, embedded)
        check(f"{c}: welcome dialog", wait_until(lambda f=f: dialog(f)["title"] == welcome))
        check(f"{c}: buttons", dialog(f)["buttons"] == [["Skip", False], ["Import backups", False], ["Import firmware", False]],
              str(dialog(f)["buttons"]))
        page.screenshot(path=out / f"first-start-dialog-{c}.png")
        # An import started here comes back to the welcome dialog when it is cancelled
        f.locator("#dlg-btns button", has_text="Import backups").click()
        check(f"{c}: backup import from the welcome dialog", wait_until(lambda f=f: dialog(f)["title"] == "Import backups"))
        f.locator("#dlg-btns button", has_text="Cancel").click()
        check(f"{c}: Cancel returns to the welcome dialog", wait_until(lambda f=f: dialog(f)["title"] == welcome))
        f.click("#dlg-x")
        notice = f.locator("#notice")
        check(f"{c}: notice bar", notice.is_visible() and "First start" in notice.text_content())
        check(f"{c}: Check now disabled", f.locator("#scan").is_disabled() and "first-start" in (f.get_attribute("#scan", "data-tip") or ""))
        page.screenshot(path=out / f"first-start-notice-{c}.png")
        f.locator("#notice button", has_text="Import firmware").click()
        check(f"{c}: import dialog from the notice", wait_until(lambda f=f: dialog(f)["title"] == "Import firmware"))
        f.click("#dlg-x")
        f.locator("#notice button", has_text="Import backups").click()
        check(f"{c}: backup import from the notice", wait_until(lambda f=f: dialog(f)["title"] == "Import backups"))
        f.click("#dlg-x")
        page.reload()
        f = ui_frame(page, embedded)
        f.wait_for_selector("#dev-cards table")
        page.wait_for_timeout(300)
        check(f"{c}: dialog only once", not f.evaluate("() => document.getElementById('dlg').open"))
        check(f"{c}: notice stays until answered", f.locator("#notice").is_visible())
        if index == len(cases) - 1:   # answers the question: last case only
            # An import started here comes back into the welcome dialog with its result; the
            # question stays open (no check) until Close
            d = _import_file(f, '#notice button:has-text("Import firmware")', store_file[0], store_file[1])
            check(f"{c}: welcome import checked", "nothing was changed" in d["body"], d["body"][:200])
            f.locator("#dlg-body label.check input").check()
            f.locator("#dlg-btns button").last.click()
            check(f"{c}: result in the welcome dialog", wait_until(lambda f=f: dialog(f)["title"] == welcome
                                                                and "stored as “Imported”" in dialog(f)["body"]), dialog(f)["body"][:200])
            check(f"{c}: Close and the other import", dialog(f)["buttons"] == [["Close", False], ["Import backups", False]],
                  str(dialog(f)["buttons"]))
            check(f"{c}: Check now disabled until Close", f.locator("#scan").is_disabled())
            page.screenshot(path=out / f"first-start-result-{c}.png")
            f.locator("#dlg-btns button", has_text="Close").click()
            check(f"{c}: Close removes the notice", wait_until(f.locator("#notice").is_hidden))
            check(f"{c}: Check now enabled", wait_until(f.locator("#scan").is_enabled))
        check(f"{c}: no overflow", f.evaluate(OVERFLOW_JS) <= 0)
        check(f"{c}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()
